"""
THE CTO'S CODE DRAFTING TOOL: draft_code_fix(description, file_paths) -> dict. Step 2 of the CTO code-writing capability: Qwen-Coder (qwen_client.qwen_generate_code) WRITES the new code, Python's difflib makes
the patch, and the patch goes on through the existing hotfix workflow: emergency_fetch -> draft_code_fix -> propose_hotfix -> run_sandbox_tests -> coo_approve_hotfix -> create_emergency_pr.

WHAT IT DOES, IN ORDER. Nothing is written to the real code, to emergency_fixes/ or to git: it only RETURNS a patch.
  1. The description is checked (text, not empty, at most hs.MAX_FIELD_CHARS, no secret).
  2. EVERY path is checked BEFORE any file is read: hotfix_support.check_fix_path, the same rule propose_hotfix applies. Only .py files under backend/app/ or backend/scripts/, never core infrastructure
     (chief_of_staff.py, memory_controller.py, main.py, the registries, the emergency tools, the sandbox, the admin API, this module), never governance, tests, config or anything that holds a secret. One bad
     path refuses the whole request: no file is read and no model is called. At most hs.MAX_FILES paths.
  3. Each file is read (read only, through hotfix_io.read_sources: not a symlink, inside the repository, UTF-8). A path that does not exist is NOTED as a new file. A file that holds a secret is refused:
     the file text goes to Alibaba Cloud, so a secret must never be in it.
  4. One Qwen-Coder call per file, each on its OWN: the prompt names the file and the goal and the file's current text is the context. The model never sees the other files of the request.
  5. The reply is checked: it is written to a temporary file in a throw-away directory and py_compile'd (compiled, never run); it must hold no secret.
  6. THE PATCH IS NEVER WRITTEN BY THE MODEL. The model returns whole-file code; difflib.unified_diff makes the diff (hotfix_support.canonical_diff, the exact format propose_hotfix stores and ``git apply`` takes).
     The diff is then READ BACK with propose_hotfix's own parser and must reproduce the new code exactly, or the draft fails: a patch that propose_hotfix could not apply is never returned.
  7. ONE AdminAuditLog row, action ``cto_draft_code_fix`` (actor ai_cto), for EVERY call: refused, failed or ok. It holds the paths, the outcome, a reason code, a hash and length of the description and of the
     diff, and line counts: never the description, the code or the diff. FAIL CLOSED, like emergency_fetch: if the row cannot be written the patch is withheld (no audit, no patch).

RETURNS {success, patch_content, files_modified, error_message, audit_id, new_files, warnings, stats, diff_sha256, next_step}. ALL OR NOTHING: if any file fails, success is False and patch_content is "" (half of a
multi-file change is not a change). files_modified lists only the files whose code changed. NEVER RAISES.

LIMITS (stated plainly):
  * WHOLE-FILE REWRITE. A file longer than qwen_client.CODER_MAX_CONTEXT_CHARS (24,000 characters) is REFUSED: the client clips its context, and a rewrite from a clipped file would silently drop the rest of it.
    Many files in backend/app are bigger, so this tool suits small files today. Drafting a section of a large file is not built.
  * A rewrite can lose code. The model is told to keep everything not named in the goal and the draft WARNS when a top-level function or class disappears, but it cannot prove behaviour is kept: the diff, the sandbox
    tests and the COO's review are the controls.
  * NEW FILES are drafted (diff from /dev/null) and listed in ``new_files``, but propose_hotfix MODIFIES EXISTING FILES ONLY and refuses such a patch: a new file needs a different path through review.
  * ``warnings`` also says when the new code adds something propose_hotfix will refuse (process, network or dynamic-import code) or a patch longer than it accepts.
  * The files of one request are drafted independently: a change that needs two files to agree is not coordinated by the model.
  * The one write outside the repository is the compile check's temporary directory, deleted straight away.
  * Qwen-Coder has never been called for real (see qwen_client.py): the cost is estimated, and no key means success False.
  * NOT OFFERED TO THE CTO MODEL YET: SPEC is defined, but cto_agent.py does not list it or run it (its tool list is pinned by tests). Wiring it in is a separate step.
"""

from __future__ import annotations

import ast
import asyncio
import difflib
import logging
import py_compile
import tempfile
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Optional

from app.agents import cto_emergency_tools as et
from app.agents import hotfix_io as hio
from app.agents import hotfix_support as hs
from app.governance import qwen_client

logger = logging.getLogger(__name__)

TOOL_NAME = "draft_code_fix"
AUDIT_ACTION, AUDIT_TARGET = "cto_draft_code_fix", "CodeDraft"
MIN_OUTPUT_TOKENS = 4000  # the same floor as qwen_generate_code's default
TOKEN_CHARS = 3  # characters per token assumed when sizing the answer limit: lower than the usual 4, so the limit errs high (the client's own ceiling still applies)
OUTPUT_HEADROOM_TOKENS = 1500

SPEC: dict[str, Any] = {
    "name": TOOL_NAME,
    "description": (
        "Draft a code change with Qwen-Coder and get it back as a unified diff. It REWRITES each file you name as a whole, so give it small .py files under backend/app/ or backend/scripts/ (a file over "
        f"{qwen_client.CODER_MAX_CONTEXT_CHARS} characters is refused; never core infrastructure, governance, tests, config or secrets; at most {hs.MAX_FILES} files). description is the goal: what to change and why. "
        "The diff is made by code (difflib), checked to compile and to apply, and returned as patch_content: it is NOT applied, saved or deployed. Pass patch_content UNCHANGED to propose_hotfix (with the same files as "
        "affected_files), then run_sandbox_tests. On failure success is false and error_message says why. Every call is audited (cto_draft_code_fix). Read the diff: a rewrite can lose code."
    ),
    "input_schema": {
        "type": "object",
        "properties": {
            "description": {"type": "string", "description": "The goal of the change: what to change and why, in a few sentences. No secrets."},
            "file_paths": {"type": "array", "items": {"type": "string"}, "description": f"Repository paths to rewrite, for example backend/app/agents/widget.py (at most {hs.MAX_FILES})."},
        },
        "required": ["description", "file_paths"],
    },
}


class DraftStop(Exception):
    """A draft that ends early. ``outcome`` is ``refused`` (the request was not acceptable: nothing was sent to any model) or ``failed`` (it was accepted but no usable code came out); ``reason`` is a short
    code for the audit row; ``message`` is plain text for the model and never holds a secret or more than a clipped name of what was sent."""

    def __init__(self, outcome: str, reason: str, message: str) -> None:
        super().__init__(message)
        self.outcome, self.reason, self.message = outcome, reason, message


@dataclass(frozen=True)
class FileDraft:
    """One file's draft: ``original`` is None for a file that does not exist yet (a new file)."""

    path: str
    original: Optional[str]
    updated: str

    @property
    def is_new(self) -> bool:
        return self.original is None

    @property
    def changed(self) -> bool:
        return self.updated != self.original


# ------------------------------------------------------------------------------------------------ checks before any model call
def _check_description(description: Any) -> str:
    if not isinstance(description, str) or not description.strip():
        raise DraftStop("refused", "invalid_request", "description is empty: say what the change should do and why")
    if len(description) > hs.MAX_FIELD_CHARS:
        raise DraftStop("refused", "invalid_request", f"description is longer than {hs.MAX_FIELD_CHARS} characters: shorten it")
    if hs.contains_secret(description):
        raise DraftStop("refused", "secret_detected", "REFUSED: description contains something that looks like a secret (a key, a token or a password). Remove it and try again. Nothing was sent anywhere.")
    return " ".join(description.split())


def _check_paths(file_paths: Any) -> list[str]:
    """The clean paths, or a refusal. ALL are checked before anything is read."""
    try:
        return [path for path, _ in hs.clean_affected(file_paths)]
    except hs.HotfixError as exc:
        raise DraftStop("refused", "path_refused", hs.redact(str(exc))) from None


def _read_current(path: str) -> Optional[str]:
    """The file's text, or None when it does not exist (a new file). Read only. Raises DraftStop for a file that cannot be used or must not be sent to the model."""
    target = hio.repo_dir() / path
    if not target.is_symlink() and not target.exists():
        return None
    try:
        text = hio.read_sources([path])[path]
    except hs.HotfixError as exc:
        raise DraftStop("refused", "file_unusable", hs.redact(str(exc))) from None
    if len(text) > qwen_client.CODER_MAX_CONTEXT_CHARS:
        raise DraftStop("refused", "file_too_large", f"{path} is {len(text)} characters: more than the {qwen_client.CODER_MAX_CONTEXT_CHARS} Qwen-Coder can be shown, and a rewrite from a clipped file would drop the rest. "
                                                     "Pick a smaller file; drafting part of a large file is not supported.")
    if hs.contains_secret(text):
        raise DraftStop("refused", "secret_in_source", f"{path} holds something that looks like a secret, and its text would be sent to Alibaba Cloud. It was not sent.")
    return text


# ------------------------------------------------------------------------------------------------ the model call and what is checked on its answer
def _prompt(path: str, description: str, original: Optional[str]) -> str:
    if original is None:
        return (f"You are an expert Python developer. The file {path} does not exist yet. Please write the entire file to achieve the following goal: {description}. "
                "Return ONLY the complete Python code, no explanations.")
    return (f"You are an expert Python developer. Here is the current code for {path}. Please rewrite the entire file to achieve the following goal: {description}. "
            "Maintain all existing functionality not mentioned in the goal. Return ONLY the complete, updated Python code, no explanations.")


def _answer_limit(original: Optional[str]) -> int:
    """A rewrite is about as long as the file: room for that and the change, never below the default (qwen_generate_code applies its own ceiling)."""
    return max(MIN_OUTPUT_TOKENS, len(original or "") // TOKEN_CHARS + OUTPUT_HEADROOM_TOKENS)


def _normalise(code: str, original: Optional[str]) -> str:
    """The reply in the file's own style: its newline style and its final newline (the client strips the reply, so the last newline is gone)."""
    text = code.replace("\r\n", "\n").rstrip("\n")
    if original is None or original.endswith("\n"):
        text += "\n"
    return text.replace("\n", "\r\n") if original is not None and "\r\n" in original else text


def _compile_error(path: str, text: str) -> Optional[str]:
    """None when ``text`` compiles. It is written to a temporary file in a throw-away directory and py_compile'd (compiled, never run); the directory is deleted at once."""
    with tempfile.TemporaryDirectory(prefix="draft_code_fix_") as folder:
        source = Path(folder) / (Path(path).name or "draft.py")
        source.write_bytes(text.encode("utf-8"))
        try:
            py_compile.compile(str(source), cfile=str(Path(folder) / "draft.pyc"), doraise=True)
        except py_compile.PyCompileError as exc:
            inner = exc.exc_value
            line = getattr(inner, "lineno", None)
            return f"{path} does not compile ({'line ' + str(line) + ': ' if line else ''}{getattr(inner, 'msg', None) or type(inner).__name__})"
    return None


def _definitions(text: str) -> set[str]:
    """The names of the top-level functions and classes of ``text`` (an empty set when it does not parse)."""
    try:
        tree = ast.parse(text)
    except (SyntaxError, ValueError, RecursionError):
        return set()
    return {node.name for node in tree.body if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef))}


async def _write_file(path: str, original: Optional[str], description: str) -> FileDraft:
    """One Qwen-Coder call for one file, then the checks on its answer. Raises DraftStop."""
    # the client is blocking (a network call of up to CODER_TIMEOUT_SECONDS): off the event loop, so the server keeps answering
    reply = await asyncio.to_thread(qwen_client.qwen_generate_code, _prompt(path, description, original), original, _answer_limit(original))
    if not isinstance(reply, str) or not reply.strip():
        why = ("Qwen-Coder is not configured (it needs QWEN_API_KEY or DASHSCOPE_API_KEY and QWEN_BASE_URL)" if not qwen_client.coder_enabled()
               else "Qwen-Coder returned no code (a failure, its circuit breaker is open, its spend cap QWEN_CODER_SPEND_CAP_USD is reached, or the answer was cut off)")
        raise DraftStop("failed", "qwen_no_code", f"{why}. Nothing was drafted for {path}.")
    updated = _normalise(reply, original)
    problem = _compile_error(path, updated)
    if problem:
        raise DraftStop("failed", "compile_failed", f"The code Qwen-Coder wrote for {path} is not valid Python: {problem}. No patch was made.")
    if hs.contains_secret(updated):
        raise DraftStop("failed", "secret_in_output", f"The code Qwen-Coder wrote for {path} contains something that looks like a secret. It was discarded.")
    return FileDraft(path, original, updated)


# ------------------------------------------------------------------------------------------------ the patch (difflib, never the model)
def _new_file_diff(path: str, text: str) -> str:
    lines = difflib.unified_diff([], text.splitlines(keepends=True), fromfile="/dev/null", tofile=f"b/{path}", n=3)
    body = "".join(line if line.endswith("\n") else line + "\n\\ No newline at end of file\n" for line in lines)
    return f"diff --git a/{path} b/{path}\nnew file mode 100644\n{body}"


def _file_diff(draft: FileDraft) -> str:
    if draft.is_new:
        return _new_file_diff(draft.path, draft.updated)
    return hs.canonical_diff({draft.path: draft.original}, {draft.path: draft.updated})  # difflib.unified_diff with exact headers and counts


def _line_counts(diff: str) -> list[int]:
    """[lines added, lines removed] in one file's diff (its header lines are not counted)."""
    body = diff.split("\n+++ ", 1)[-1].split("\n", 1)[-1].splitlines()
    return [sum(1 for ln in body if ln.startswith("+")), sum(1 for ln in body if ln.startswith("-"))]


def _check_round_trip(drafts: list[FileDraft], diff_of: dict[str, str]) -> None:
    """The patch must read back, with propose_hotfix's OWN parser, to exactly the new code. Existing files only (propose_hotfix cannot read a new file)."""
    for draft in drafts:
        if draft.is_new:
            continue
        try:
            back = hs.apply_patch(diff_of[draft.path], {draft.path: draft.original}, [draft.path])[draft.path]
        except hs.HotfixError as exc:
            raise DraftStop("failed", "diff_invalid", f"The patch for {draft.path} could not be read back ({hs.redact(str(exc))[:160]}). It was not returned.") from None
        if back != draft.updated:
            raise DraftStop("failed", "diff_invalid", f"The patch for {draft.path} does not reproduce the new code when applied. It was not returned.")


def _warnings(drafts: list[FileDraft], diff: str) -> list[str]:
    found: list[str] = []
    for draft in drafts:
        if draft.is_new:
            found.append(f"{draft.path} is a NEW file: propose_hotfix modifies existing files only and will refuse this patch.")
            continue
        lost = sorted(_definitions(draft.original) - _definitions(draft.updated))
        if lost:
            found.append(f"{draft.path}: the rewrite removed top-level definitions {', '.join(lost[:8])}. Check this was meant.")
    added = hs.scan_added_code({d.path: d.updated for d in drafts}, {d.path: d.original or "" for d in drafts})
    if added:
        found.append("The new code adds something propose_hotfix will refuse (process, network or dynamic-import code): " + "; ".join(added[:3]))
    if len(diff) > hs.MAX_PATCH_CHARS:
        found.append(f"The patch is {len(diff)} characters: propose_hotfix accepts at most {hs.MAX_PATCH_CHARS}.")
    return found


# ------------------------------------------------------------------------------------------------ the result and the audit row
def _paths_for_log(raw: Any) -> Any:
    """The paths as the audit row records them: what was ASKED (clipped, key-free), so a refused request is as visible as an accepted one."""
    if isinstance(raw, (list, tuple)):
        return [et._clip(p if isinstance(p, str) else (p.get("path") if isinstance(p, dict) else p), 120) for p in list(raw)[:10]]
    return None if raw is None else et._clip(raw, 120)


def _out(success: bool, *, patch: str = "", files: Any = (), error: str = "", audit_id: Optional[int] = None, new_files: Any = (), warnings: Any = (), stats: Optional[dict] = None,
         sha: Optional[str] = None, next_step: Optional[str] = None) -> dict[str, Any]:
    return {"success": success, "patch_content": patch, "files_modified": list(files), "error_message": error, "audit_id": audit_id, "new_files": list(new_files), "warnings": list(warnings),
            "stats": stats or {}, "diff_sha256": sha, "next_step": next_step}


async def _stopped(stop: DraftStop, base: dict[str, Any]) -> dict[str, Any]:
    audit_id = await et._audit({**base, "outcome": stop.outcome, "reason": stop.reason}, base["description_sha"] or "none", AUDIT_ACTION, AUDIT_TARGET)
    return _out(False, error=stop.message, audit_id=audit_id)


async def _draft(description: Any, file_paths: Any, base: dict[str, Any]) -> dict[str, Any]:
    goal = _check_description(description)
    paths = _check_paths(file_paths)  # every path, BEFORE any read or any model call
    sources = {path: _read_current(path) for path in paths}  # every file read and checked BEFORE any model call
    drafts: list[FileDraft] = []
    for path in paths:  # one at a time, each on its own; the first failure stops the rest (no more spend on a draft that cannot be returned)
        drafts.append(await _write_file(path, sources[path], goal))
    changed = [d for d in drafts if d.changed]
    if not changed:
        raise DraftStop("failed", "no_change", "Qwen-Coder returned the code unchanged: there is nothing to patch. Say more precisely what should change.")
    diff_of = {d.path: _file_diff(d) for d in changed}
    _check_round_trip(changed, diff_of)
    diff = "".join(diff_of[path] for path in sorted(diff_of))
    sha = hs.sha16(diff)
    stats = {path: _line_counts(text) for path, text in diff_of.items()}
    warnings = _warnings(changed, diff)
    files = [d.path for d in changed]
    new_files = [d.path for d in changed if d.is_new]
    audit_id = await et._audit({**base, "outcome": "ok", "files_modified": files, "new_files": new_files, "stats": stats, "diff_sha256": sha, "patch_chars": len(diff), "warnings": len(warnings),
                                "model": qwen_client.coder_model()}, sha, AUDIT_ACTION, AUDIT_TARGET)
    if audit_id is None:  # no audit, no patch
        return _out(False, error="The audit row could not be written, so the patch was withheld (no audit, no patch). Try again in a moment.")
    return _out(True, patch=diff, files=files, audit_id=audit_id, new_files=new_files, warnings=warnings, stats=stats, sha=sha,
                next_step="Call propose_hotfix with the incident_id from emergency_fetch, a fix_description, affected_files = files_modified and patch_content = this patch_content, UNCHANGED. Then run_sandbox_tests. "
                          "Nothing was applied to the real code and nothing was deployed.")


async def draft_code_fix(description: str, file_paths: list[str], *, now: datetime | None = None) -> dict[str, Any]:
    """
    The CTO's draft_code_fix tool: see the module docstring. RETURNS {success, patch_content, files_modified, error_message, audit_id, new_files, warnings, stats, diff_sha256, next_step}.
    NEVER RAISES. Changes no real file and runs no git. Every call writes one audit row (cto_draft_code_fix).
    """
    stamp = (now or datetime.now(timezone.utc)).isoformat(timespec="seconds")
    base = {"requested_at": stamp, "files": _paths_for_log(file_paths), "description_sha": hs.sha16(description) if isinstance(description, str) else None,
            "description_chars": len(description) if isinstance(description, str) else None}
    try:
        return await _draft(description, file_paths, base)
    except DraftStop as stop:
        return await _stopped(stop, base)
    except Exception as exc:  # a tool must never take the app down
        logger.error("cto_code_tools: draft_code_fix failed unexpectedly (%s)", type(exc).__name__)
        return await _stopped(DraftStop("failed", "unexpected_error", f"The draft failed unexpectedly ({type(exc).__name__}). Nothing was kept."), base)
