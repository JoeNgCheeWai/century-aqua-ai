"""
THE PURE HALF of the CTO's hotfix tools (cto_emergency_tools.propose_hotfix / run_sandbox_tests): what a hotfix may touch, how a patch is read, checked and applied, which tests cover it, how test output is
read, and what the incident report says. No database, no network, no subprocess, and it never touches a file: every function takes text and returns text, so it is tested directly.

WHAT A HOTFIX MAY TOUCH. Only existing ``.py`` files under backend/app/ or backend/scripts/, at most MAX_FILES. Never (1) what execution_plan.check_path already protects for every agent (governance: audit, kill
switch, immune system; the tool router; the authorization and security files; CI; deployment files; anything that holds a secret), nor (2) CORE_INFRASTRUCTURE: the Chief of Staff, the memory controllers, the
registries, the model-call wrapper, main.py, the admin API, the other guard modules and the emergency tools and sandbox themselves. A hotfix must not be able to rewrite its own cage. Tests are not allowed
either (a fix must not weaken the tests that judge it). A patch may only MODIFY an existing file: no new file, no delete, no rename, no mode change, no binary.

HOW A PATCH IS READ. A unified diff, parsed STRICTLY for the files it touches (its headers decide, whatever ``affected_files`` says; the two must agree) and LENIENTLY for hunk numbers, which models get wrong:
a hunk is placed by its context, searched up to SEARCH_LINES either way. It is applied HERE, never by ``git apply`` (which, run in the repository, could patch the real files). The accepted patch is then
RE-WRITTEN as a canonical diff (``canonical_diff``): the stored file is exactly what was tested. The patched file must still compile.

SECRETS. ``contains_secret``: the shared redactor plus patterns it misses (found while testing Step 1: its ``sk-`` pattern needs 32 characters). A patch or description with one is refused whole.
"""

from __future__ import annotations

import ast
import difflib
import hashlib
import re
from typing import Any, Mapping, Sequence

from app.agents import execution_plan as plan_rules

ALLOWED_PREFIXES = ("backend/app/", "backend/scripts/")
CORE_INFRASTRUCTURE = (
    "backend/app/orchestration/chief_of_staff.py", "backend/app/orchestration/memory_controller.py", "backend/app/orchestration/agent_registry.py", "backend/app/orchestration/llm_executor.py",
    "backend/app/orchestration/optimization_engine.py", "backend/app/memory/", "backend/app/agents/registry.py", "backend/app/agents/memory_tools.py", "backend/app/agents/exec_tools.py",
    "backend/app/agents/llm_cache.py", "backend/app/agents/model_tiers.py", "backend/app/agents/guard_rules.py", "backend/app/agents/dr_aqua_guards.py", "backend/app/agents/cto_emergency_tools.py",
    "backend/app/agents/hotfix_support.py", "backend/app/agents/hotfix_io.py", "backend/app/agents/sandbox_runner.py", "backend/app/agents/sandbox_guard.py", "backend/app/agents/hotfix_git.py", "backend/app/agents/coo_emergency_tools.py",
    "backend/app/agents/coo_tools.py", "backend/app/agents/cto_code_tools.py", "backend/app/main.py", "backend/app/api/admin/",
)
MAX_FILES = 5
MAX_PATCH_CHARS = 60_000
MAX_SOURCE_BYTES = 400_000
SEARCH_LINES = 50  # how far from its stated line a hunk may sit and still be placed by its context
MAX_FIELD_CHARS = 4_000


class HotfixError(ValueError):
    """A hotfix request or patch that is refused. The message is plain text for the model and never holds a secret or more than a clipped name of what was sent."""


def check_fix_path(path: Any) -> str:
    """A clean repository-relative path a hotfix may modify, or HotfixError saying why not. Pure. ``app/x.py`` and ``scripts/x.py`` (relative to backend/, as a diff made inside backend/ writes them) are
    accepted and returned as ``backend/app/x.py``, so the same file always has one name."""
    if isinstance(path, str) and path.strip().startswith(("app/", "scripts/")):
        path = "backend/" + path.strip()
    try:
        clean = plan_rules.check_path(path)  # relative, no .., no backslash, not a protected file for ANY agent
    except plan_rules.PlanError as exc:
        raise HotfixError(plan_rules.redact_secrets(str(exc))[:160]) from None
    low = clean.lower()
    if not low.endswith(".py"):
        raise HotfixError(f"{clean[:80]} is not a Python file: a hotfix may only change .py files")
    if not any(low.startswith(prefix) for prefix in ALLOWED_PREFIXES):
        raise HotfixError(f"{clean[:80]} is outside the allowed paths ({', '.join(ALLOWED_PREFIXES)})")
    if any(low.startswith(core) for core in CORE_INFRASTRUCTURE):
        raise HotfixError(f"{clean[:80]} is core infrastructure (guardrails, routing, memory, registries) and a hotfix may not change it")
    return clean


def clean_affected(raw: Any) -> list[tuple[str, str]]:
    """[(path, reason)] from ``affected_files``: strings, or {"path", "reason"} objects (models send both). De-duplicated, at most MAX_FILES, every path checked. Raises HotfixError."""
    if not isinstance(raw, (list, tuple)) or not raw:
        raise HotfixError("affected_files must be a non-empty list of repository paths such as backend/app/agents/cto_agent.py")
    if len(raw) > MAX_FILES:
        raise HotfixError(f"affected_files has {len(raw)} paths; a hotfix may change at most {MAX_FILES}")
    out: list[tuple[str, str]] = []
    seen: set[str] = set()
    for item in raw:
        path, reason = (item.get("path"), item.get("reason")) if isinstance(item, Mapping) else (item, "")
        clean = check_fix_path(path)
        if clean.lower() not in seen:
            seen.add(clean.lower())
            out.append((clean, " ".join(reason.split())[:300] if isinstance(reason, str) else ""))
    return out


# ------------------------------------------------------------------------------------------------ secrets
_EXTRA_SECRET = re.compile(r"\bsk-[A-Za-z0-9_-]{20,}|\bBearer\s+[A-Za-z0-9._~+/=-]{20,}|\bAIza[0-9A-Za-z_-]{35}|\bpcsk_[A-Za-z0-9_]{20,}|\bnpg_[A-Za-z0-9]{8,}|\bvercel_blob_rw_[A-Za-z0-9_-]{10,}")
_URL_PASSWORD = re.compile(r"\b[a-z][a-z0-9+.-]*://[^\s:@/\"'`]+:([^\s@/\"'`]+)@")
_PLACEHOLDER_PASSWORDS = frozenset({"password", "pass", "passwd", "pwd", "secret", "changeme", "change-me", "xxxx", "xxxxxxxx", "user", "token", "example"})


def contains_secret(text: Any) -> bool:
    """True when ``text`` holds something that looks like a key, a token or a URL with a real-looking password. The shared redactor first, then the extra patterns. Pure; never raises."""
    if not isinstance(text, str):
        return False
    if plan_rules.redact_secrets(text) != text or _EXTRA_SECRET.search(text):
        return True
    return any(len(m.group(1)) >= 4 and m.group(1).lower() not in _PLACEHOLDER_PASSWORDS and not m.group(1).startswith(("<", "$", "{", "%", "[")) for m in _URL_PASSWORD.finditer(text))


def redact(text: Any) -> str:
    """``text`` with every key-shaped thing masked (the shared redactor, then the extra patterns). For anything written to a file or handed to the model."""
    return _EXTRA_SECRET.sub(plan_rules.REDACTED, plan_rules.redact_secrets(text if isinstance(text, str) else str(text)))


def sha16(text: str) -> str:
    """A short hash that identifies a text in the audit log without storing it."""
    return hashlib.sha256(text.encode("utf-8", "replace")).hexdigest()[:16]


# ------------------------------------------------------------------------------------------------ reading a patch
_HUNK = re.compile(r"^@@ -(\d+)(?:,(\d+))? \+(\d+)(?:,(\d+))? @@")
_BAD_HEADERS = re.compile(r"^(new file mode|deleted file mode|rename from|rename to|copy from|copy to|old mode|new mode|similarity index|GIT binary patch|Binary files)")


def _strip_prefix(name: str) -> str:
    """The path from a ---/+++ header: ``a/``/``b/`` removed, a trailing tab-timestamp removed. /dev/null stays as it is."""
    name = name.split("\t", 1)[0].strip().strip('"')
    return name[2:] if name.startswith(("a/", "b/")) else name


def parse_patch(patch: str) -> dict[str, list[dict[str, Any]]]:
    """
    {path: [hunk, ...]} from a unified diff, in file order. A hunk is {"lines": [(op, text)], "old": n} where op is " ", "-" or "+". Strict about what the diff TOUCHES, lenient about its numbers: the counts
    in an ``@@`` line are ignored (a hunk runs to the next header). Raises HotfixError for anything that is not a plain modification of existing files: a new file, a delete, a rename, a mode change, a
    binary patch, a path that is not allowed, or a diff with no changed line.

    A ``---`` line is a file header ONLY outside a hunk or when the next line is ``+++``; inside a hunk a line that starts ``--- `` is a removed line whose text starts ``-- `` (a SQL or Lua comment).
    """
    if not isinstance(patch, str) or not patch.strip():
        raise HotfixError("patch_content is empty: send a unified diff")
    lines = patch.replace("\r\n", "\n").split("\n")
    if lines and lines[-1] == "":  # the newline that ends the last line is not a blank context line
        lines.pop()
    files: dict[str, list[dict[str, Any]]] = {}
    current: str | None = None
    hunk: dict[str, Any] | None = None
    index = 0
    while index < len(lines):
        raw = lines[index]
        index += 1
        if _BAD_HEADERS.match(raw):
            raise HotfixError("the patch creates, deletes, renames, re-modes or is binary: a hotfix may only MODIFY existing .py files")
        if raw.startswith("--- ") and index < len(lines) and lines[index].startswith("+++ "):
            old_name, new_name = _strip_prefix(raw[4:]), _strip_prefix(lines[index][4:])
            index += 1
            if "/dev/null" in (old_name, new_name):
                raise HotfixError("the patch creates or deletes a file: a hotfix may only MODIFY existing .py files")
            if old_name != new_name:
                raise HotfixError("the patch renames a file (its --- and +++ names differ)")
            current, hunk = check_fix_path(new_name), None
            files.setdefault(current, [])
            continue
        if raw.startswith("diff --git") or raw.startswith("index "):
            hunk = None
            continue
        match = _HUNK.match(raw)
        if match:
            if current is None:
                raise HotfixError("the patch has a hunk before any file header (--- a/path, +++ b/path)")
            hunk = {"lines": [], "old": int(match.group(1))}
            files[current].append(hunk)
        elif hunk is not None:
            if raw.startswith("\\"):  # "\ No newline at end of file"
                continue
            if raw[:1] in (" ", "-", "+"):
                hunk["lines"].append((raw[0], raw[1:]))
            elif raw == "":
                hunk["lines"].append((" ", ""))  # a blank context line whose leading space an editor stripped
    for path, hunks in list(files.items()):
        hunks[:] = [h for h in hunks if any(op != " " for op, _ in h["lines"])]
        if not hunks:
            del files[path]
    if not files:
        raise HotfixError("the patch has no hunk that changes anything (expected a unified diff with ---, +++ and @@ lines)")
    if len(files) > MAX_FILES:
        raise HotfixError(f"the patch changes {len(files)} files; a hotfix may change at most {MAX_FILES}")
    return files


# ------------------------------------------------------------------------------------------------ code a hotfix may not ADD
# The sandbox guard (sandbox_runner.py) is a guard INSIDE the interpreter: code that goes below Python can step around it. So a patch may not ADD such code, and the lines it adds are checked here, before
# anything runs. Only ADDED lines are checked: existing code that mentions these names is not the hotfix's doing. LIMITS: a text check on added lines; code built from strings (getattr(os, "sys" + "tem"))
# or imported indirectly is not caught here, which is why the sandbox also has a time limit, an output cap and an environment with no secrets.
_ESCAPE_ADDED = re.compile(
    r"\b(?:ctypes|cffi|_ctypes|_socket|_io|nt|posix|winreg|_winapi|msvcrt|mmap|pty|fcntl|multiprocessing)\b"  # modules that reach below Python
    r"|\bos\.(?:system|popen|exec\w*|spawn\w*|fork\w*|startfile|posix_spawn\w*|kill|killpg|setuid|setgid|chroot)\b"  # processes and privileges
    r"|\bsubprocess\b|\bimportlib\b|\b__import__\b|\bsys\.modules\b|\bbuiltins\b|\bsandbox_runner\b|\bSandboxViolation\b"  # ways to reach or undo the guard
    r"|\b(?:eval|exec)\s*\(|\bgetattr\s*\(\s*(?:os|sys|socket|builtins|subprocess)\b"  # code built at run time, attributes fetched by name
)


def scan_added_code(patched: Mapping[str, str], sources: Mapping[str, str]) -> list[str]:
    """['path: the added line (clipped)', ...] for every line the patch ADDS (present now, absent before) that matches _ESCAPE_ADDED, at most 5. [] means nothing suspicious was added. Pure."""
    found: list[str] = []
    for path, text in patched.items():
        before = set(sources.get(path, "").splitlines())
        for line in text.splitlines():
            if line not in before and not line.lstrip().startswith("#") and _ESCAPE_ADDED.search(line):
                found.append(f"{path}: {line.strip()[:100]}")
    return found[:5]


# ------------------------------------------------------------------------------------------------ applying a patch
def _find_hunk(source: list[str], old: list[str], stated: int, start: int) -> int:
    """The 0-based index where ``old`` (a hunk's context and removed lines) sits in ``source``, searched outward from the stated line and never before ``start`` (hunks cannot overlap or reorder).
    Raises HotfixError when it is not there, or when two places match equally well."""
    if not old:  # a pure insertion with no context: only the stated line can place it
        return max(start, min(stated - 1, len(source)))
    last = len(source) - len(old)  # the last index where the hunk could still fit
    guess = min(max(start, stated - 1), max(start, last))  # a stated line past the end of the file (models get numbers wrong) is pulled back to where the hunk can fit
    low, high = max(start, guess - SEARCH_LINES), min(last, guess + SEARCH_LINES)
    hits = [i for i in range(low, high + 1) if source[i:i + len(old)] == old]
    if not hits:  # tolerate trailing-whitespace differences, but only when exactly one place fits
        loose = [i for i in range(start, len(source) - len(old) + 1) if [s.rstrip() for s in source[i:i + len(old)]] == [o.rstrip() for o in old]]
        if len(loose) == 1:
            return loose[0]
        raise HotfixError("a hunk does not match the file: its context or removed lines are not in the code at that place (read the file again and rebuild the patch)")
    ranked = sorted(hits, key=lambda i: abs(i - guess))
    if len(ranked) > 1 and abs(ranked[0] - guess) == abs(ranked[1] - guess):
        raise HotfixError("a hunk matches the file in more than one place equally well: add more context lines so it is unambiguous")
    return ranked[0]


def apply_hunks(original: str, hunks: Sequence[Mapping[str, Any]]) -> str:
    """``original`` with ``hunks`` applied, each placed by its context. Keeps the file's own newline style. Raises HotfixError when a hunk does not fit."""
    newline = "\r\n" if "\r\n" in original else "\n"
    trailing = original.endswith("\n")
    source = original.replace("\r\n", "\n").split("\n")
    if trailing:
        source.pop()
    out: list[str] = []
    position = 0
    for hunk in hunks:
        old = [text for op, text in hunk["lines"] if op in (" ", "-")]
        new = [text for op, text in hunk["lines"] if op in (" ", "+")]
        at = _find_hunk(source, old, int(hunk.get("old") or 1), position)
        out.extend(source[position:at])
        out.extend(new)
        position = at + len(old)
    out.extend(source[position:])
    return newline.join(out) + (newline if trailing else "")


def check_python(path: str, text: str) -> None:
    """Raises HotfixError when ``text`` (the patched file) is not valid Python. Compiles only; nothing runs."""
    try:
        ast.parse(text, filename=path)
    except SyntaxError as exc:
        raise HotfixError(f"{path} would not compile after the patch (line {exc.lineno}: {exc.msg})") from None
    except (ValueError, RecursionError):
        raise HotfixError(f"{path} would not compile after the patch") from None


def apply_patch(patch: str, sources: Mapping[str, str], declared: Sequence[str]) -> dict[str, str]:
    """
    {path: patched text} for every file the patch touches. ``sources`` is {path: current text} of the files the caller read; ``declared`` is the validated ``affected_files``. The two must AGREE: a patch that
    touches a file that was not declared (or declares one it does not change) is refused, so the report can never list different files from the ones tested. Every patched file must still compile.
    Raises HotfixError. Pure.
    """
    touched = parse_patch(patch)
    have, want = {p.lower() for p in touched}, {p.lower() for p in declared}
    if have != want:
        extra, missing = sorted(have - want), sorted(want - have)
        raise HotfixError("affected_files and the patch disagree" + (f": the patch also changes {', '.join(extra)[:120]}" if extra else "") + (f": the patch does not change {', '.join(missing)[:120]}" if missing else ""))
    patched: dict[str, str] = {}
    for path, hunks in touched.items():
        original = sources.get(path)
        if original is None:
            raise HotfixError(f"{path} does not exist in the code (a hotfix modifies existing files only)")
        updated = apply_hunks(original, hunks)
        if updated == original:
            raise HotfixError(f"the patch makes no change to {path}")
        check_python(path, updated)
        patched[path] = updated
    return patched


def canonical_diff(sources: Mapping[str, str], patched: Mapping[str, str]) -> str:
    """The patch as a clean unified diff (headers a/path b/path, exact hunk numbers and counts), in path order. This is what is stored, so it is exactly what was tested, and it applies with ``git apply``."""
    chunks = []
    for path in sorted(patched):
        diff = difflib.unified_diff(sources[path].splitlines(keepends=True), patched[path].splitlines(keepends=True), fromfile=f"a/{path}", tofile=f"b/{path}", n=3)
        text = "".join(line if line.endswith("\n") else line + "\n\\ No newline at end of file\n" for line in diff)
        chunks.append(f"diff --git a/{path} b/{path}\n{text}")
    return "".join(chunks)


# ------------------------------------------------------------------------------------------------ which tests cover a patch
MAX_TEST_MODULES = 12  # a patched module imported by dozens of test files would make an "affected" run as slow as a full one; the NAMED tests always run, importers fill the rest
SLOW_TESTS_NOTE = "more test files import these modules than the affected-scope cap allows; run test_scope 'full' before approval"


def test_modules_for(paths: Sequence[str], test_names: Sequence[str], sources: Mapping[str, str] | None = None) -> tuple[list[str], bool]:
    """
    (the test modules (``tests.test_x``) that cover the patched files, whether the list was CAPPED). Two tiers: (1) tests NAMED for the module (cto_agent.py -> test_cto_agent.py, test_cto_agent_x.py): always
    included; (2) when ``sources`` {test file name: its text} is given, tests that IMPORT the module (``from app.agents import cto_agent`` / ``import app.agents.cto_agent``), added in name order until
    MAX_TEST_MODULES. Pure: the caller reads the files.
    """
    named: set[str] = set()
    importers: set[str] = set()
    for path in paths:
        stem = path.rsplit("/", 1)[-1].removesuffix(".py")
        dotted = path.removeprefix("backend/").removesuffix(".py").replace("/", ".")
        parent, _, leaf = dotted.rpartition(".")
        pattern = re.compile(rf"(?m)^\s*(?:from\s+{re.escape(parent)}\s+import\s+[^\n]*\b{re.escape(leaf)}\b|import\s+{re.escape(dotted)}\b|from\s+{re.escape(dotted)}\s+import)") if parent else None
        for name in test_names:
            if not (name.startswith("test_") and name.endswith(".py")):
                continue
            base = name.removesuffix(".py")
            if base == f"test_{stem}" or base.startswith(f"test_{stem}_"):
                named.add(f"tests.{base}")
            elif pattern is not None and pattern.search((sources or {}).get(name, "")):
                importers.add(f"tests.{base}")
    chosen = sorted(named)
    room = max(0, MAX_TEST_MODULES - len(chosen))
    extra = sorted(importers - named)
    return chosen + extra[:room], len(extra) > room



# ------------------------------------------------------------------------------------------------ reading test output
_RAN = re.compile(r"^Ran (\d+) tests? in ")
_VERDICT = re.compile(r"^(OK|FAILED)(?: \(([^)]*)\))?\s*$", re.M)
_SUMMARY_PART = re.compile(r"(failures|errors|skipped|expected failures|unexpected successes)=(\d+)")
_FAIL_LINE = re.compile(r"^(FAIL|ERROR): (\S+)", re.M)


def parse_test_output(output: str) -> dict[str, Any]:
    """
    {total, passed, failed, errors, skipped, parsed, failing: [test names]} from a ``python -m unittest`` run (stdout + stderr together). ``parsed`` is False when no ``Ran N tests`` line was found (the run
    crashed or timed out); the counts are then all 0 and the caller must say so, never report them as a pass. passed = total - failures - errors - skipped.
    """
    text = output if isinstance(output, str) else ""
    ran = None
    for match in re.finditer(r"(?m)^Ran (\d+) tests? in ", text):
        ran = match
    if ran is None:
        return {"total": 0, "passed": 0, "failed": 0, "errors": 0, "skipped": 0, "parsed": False, "failing": []}
    verdicts = _VERDICT.findall(text[ran.end():])
    parts = dict((k, int(v)) for k, v in _SUMMARY_PART.findall(verdicts[-1][1])) if verdicts else {}
    total, failed, errors, skipped = int(ran.group(1)), parts.get("failures", 0), parts.get("errors", 0), parts.get("skipped", 0)
    failing = []
    for kind, name in _FAIL_LINE.findall(text):
        if name not in failing:
            failing.append(name)
    return {"total": total, "passed": max(0, total - failed - errors - skipped), "failed": failed, "errors": errors, "skipped": skipped, "parsed": True, "failing": failing[:20]}


def summarise_output(output: str, limit: int = 2000) -> str:
    """A bounded, secret-free summary of test output: the tail (where the verdict and the failures are), redacted, cut to ``limit`` characters with a marker saying so."""
    text = redact(output or "").strip()
    if len(text) <= limit:
        return text
    return "[... earlier output cut ...]\n" + text[-(limit - 30):]


# ------------------------------------------------------------------------------------------------ the incident report
REPORT_SECTIONS = ("Incident Summary", "Root Cause", "Proposed Fix", "Affected Files", "Test Plan", "Rollback Plan")


def _para(text: Any, limit: int = MAX_FIELD_CHARS) -> str:
    """A model-written field as report text: key-free, control characters out, a heading cannot be forged inside it (a line starting # is indented), bounded."""
    clean = redact(re.sub(r"[\x00-\x08\x0b\x0c\x0e-\x1f\x7f]", "", str(text or "")))[:limit].strip()
    return "\n".join(("    " + line) if line.lstrip().startswith("#") else line for line in clean.splitlines()) or "(not given)"


def _incident_summary(incident: Mapping[str, Any]) -> str:
    """What happened, when, and the impact, from the AUDIT ROW that opened the incident (facts, not the model's words)."""
    details = incident.get("details") if isinstance(incident.get("details"), Mapping) else {}
    lines = [f"- **Incident:** #{incident.get('id')} ({incident.get('action')}, opened by {incident.get('actorId') or 'unknown'})", f"- **When:** {incident.get('timestamp') or 'unknown'} (UTC)"]
    if incident.get("action") == "cto_emergency_fetch":
        lines.append(f"- **Triage fetch:** `{details.get('data_type')}`" + (f" with filters `{details.get('filters')}`" if details.get("filters") else "") + f", window {details.get('time_range_hours')} h, outcome `{details.get('outcome')}`")
        if details.get("total_matching") is not None:
            lines.append(f"- **What the fetch found:** {details.get('total_matching')} matching record(s) ({details.get('returned')} returned)")
    elif details:
        lines.append(f"- **Recorded detail:** {_para(str(dict(list(details.items())[:6])), 300)}")
    lines.append("- **Impact:** only what the triage data above shows; nothing else was measured. The CTO's description follows in the sections below.")
    return "\n".join(lines)


def build_report(incident: Mapping[str, Any], fix_description: str, affected: Sequence[tuple[str, str]], patch_stats: Mapping[str, tuple[int, int]], *, root_cause: str = "",
                 test_plan: str = "", rollback: str = "", test_modules: Sequence[str] = (), patch_path: str = "", diff_sha: str = "", created: str = "") -> str:
    """
    The incident report (Markdown) with the six REPORT_SECTIONS in order. The Incident Summary comes from the audit row (facts); the rest from the CTO's words, redacted. ``patch_stats`` is
    {path: (lines added, lines removed)}. Test Plan and Rollback Plan are generated when the CTO gives none, so a report is never missing one. Pure.
    """
    files = "\n".join(f"- `{path}` (+{patch_stats.get(path, (0, 0))[0]} / -{patch_stats.get(path, (0, 0))[1]}): {_para(reason, 300) if reason else 'rationale not given'}" for path, reason in affected)
    tests = ", ".join(f"`{m}`" for m in test_modules) or "no test module was found for these files (the affected-scope run will report that)"
    default_plan = (f"1. Run `run_sandbox_tests` with test_scope `affected`: {tests}.\n2. Run test_scope `full` before anyone approves deployment.\n"
                    "3. Re-run the triage fetch that opened this incident and confirm the symptom is gone.")
    default_rollback = (f"Nothing is deployed by this proposal. To discard it, delete `{patch_path or 'the patch file'}` and this report. If it is applied later, undo it with "
                        f"`git apply -R {patch_path or '<patch file>'}` from the repository root, or `git revert` the commit that applied it.")
    parts = [f"# Hotfix report: incident {incident.get('id')}", "",
             f"_Status: **pending_review**. Created {created or 'now'} by the CTO. Not applied, not deployed: it needs the COO's approval (a critical one goes to the CEO)._", "",
             "## Incident Summary", "", _incident_summary(incident), "",
             "## Root Cause", "", _para(root_cause) if root_cause else "_Not stated by the CTO._ See the triage data in the Incident Summary; the description below is the CTO's diagnosis.", "",
             "## Proposed Fix", "", _para(fix_description), "",
             "## Affected Files", "", files, "",
             "## Test Plan", "", _para(test_plan) if test_plan else default_plan, "",
             "## Rollback Plan", "", _para(rollback) if rollback else default_rollback, "",
             "---", f"Patch: `{patch_path}` (sha256 {diff_sha}). The CTO proposes; a person decides. Nothing here has been applied to the real code.", ""]
    return "\n".join(parts)


def fix_description_from_report(report: str) -> str:
    """The text of the report's ``## Proposed Fix`` section on one line (what the commit subject says), or "" when the section is missing or empty. Pure."""
    match = re.search(r"(?ms)^## Proposed Fix\s*\n(.*?)(?=^## |\Z)", report or "")
    return " ".join(match.group(1).split()) if match else ""


def report_has_all_sections(report: str) -> list[str]:
    """The REPORT_SECTIONS that are MISSING from ``report`` (an empty list when it is complete), as ``## `` headings, in order."""
    headings = re.findall(r"(?m)^## (.+?)\s*$", report or "")
    return [s for s in REPORT_SECTIONS if s not in headings]
