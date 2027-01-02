"""
THE FILE AND PROCESS HALF of the CTO's hotfix tools (cto_emergency_tools.propose_hotfix / run_sandbox_tests): the only code that reads source files, writes into backend/emergency_fixes/, builds a sandbox
copy and starts the test process. The pure half (what a patch may touch, how it is applied) is hotfix_support.py.

WHAT IT WRITES, AND WHERE. Only inside backend/emergency_fixes/ (``fixes_dir()``): the patch, the report, the test results, and a throw-away ``<id>_sandbox_<n>/`` copy deleted after every run. Every file
name is a validated incident id (digits only) plus a fixed suffix, so no model text is ever part of a path. It never writes into backend/app, backend/scripts or anywhere else, and it never runs git (the
git workflow is a later step). Source files are read from the checkout on disk, read only.

THE CHILD PROCESS. ``run_child`` starts sandbox_runner.py (the TRUSTED copy in the real checkout, never the copy inside the sandbox) with ``python -I``, an environment that holds NOTHING inherited (no API
key, no database URL, no PATH), no stdin, a working directory inside the sandbox and a hard time limit. Its output goes to a file inside the sandbox and only the tail is read back, so a test that prints
without end cannot fill memory. The guard inside it (sandbox_runner.py) refuses network, writes outside the sandbox, processes and secret files; the parent adds the time limit from OUTSIDE. ONE run at a time.

LIMITS, stated plainly: a guard inside the interpreter, not a container or a kernel sandbox (see sandbox_runner.py). The sandbox copy holds what the tests read (COPY_DIRS, COPY_FILES) but no secret file, so
a test that needs a real .env or a real database cannot pass in it: it fails or skips, and the result says so. That is the price of "no secrets in the sandbox".
"""

from __future__ import annotations

import json
import os
import shutil
import subprocess
import sys
import threading
import time
from pathlib import Path
from typing import Any, Mapping

from app.agents import hotfix_support as hs

# What the real tests read besides backend/app: found by running the CTO's own test files in a copy (the first live run failed on backend/docs/cto_rules.md). About 2 MB in all. The frontend folders are
# included because some backend tests check them (Prisma schema, mission-control files). Secrets are never copied: _IGNORE drops every .env* file, and .env.example files are added by name below.
COPY_DIRS = ("backend/app", "backend/engine", "backend/domains", "backend/tests", "backend/scripts", "backend/docs", "frontend/prisma", "frontend/src", ".github")
COPY_FILES = ("backend/requirements.txt", "backend/.env.example", "frontend/.env.example", "backend/Dockerfile", "backend/.dockerignore", "render.yaml", "vercel.json", "SYSTEM_MANUAL.md")
AFFECTED_TIMEOUT_SECONDS = 300  # 5 minutes
FULL_TIMEOUT_SECONDS = 1500  # the whole suite took about 13 minutes when this was written, so 5 minutes would make a full run always time out
OUTPUT_TAIL_BYTES = 200_000
MAX_TEST_FILE_BYTES = 400_000
_RUN_LOCK = threading.Lock()  # one sandbox run at a time: a tool must not be a way to start many test processes at once


def backend_dir() -> Path:
    return Path(__file__).resolve().parents[2]


def repo_dir() -> Path:
    """The checkout the sources are read from and the sandbox is copied from (tests replace it)."""
    return backend_dir().parent


def fixes_dir() -> Path:
    """backend/emergency_fixes/: the ONLY place this module writes (tests replace it)."""
    return backend_dir() / "emergency_fixes"


def runner_path() -> Path:
    """The TRUSTED sandbox_runner.py in the real checkout (never the copy inside a sandbox)."""
    return Path(__file__).resolve().with_name("sandbox_runner.py")


def patch_path(incident: str) -> Path:
    return fixes_dir() / f"{incident}_patch.diff"


def report_path(incident: str) -> Path:
    return fixes_dir() / f"{incident}_report.md"


def results_path(incident: str) -> Path:
    return fixes_dir() / f"{incident}_test_results.txt"


def display(path: Path) -> str:
    """A path as the model is shown it: relative to the repository, forward slashes."""
    try:
        return path.resolve().relative_to(repo_dir().resolve()).as_posix()
    except ValueError:
        return path.name


def read_sources(paths: list[str]) -> dict[str, str]:
    """{path: text} of the files as they are in the checkout. Raises HotfixError for a file that is missing, too big, a symlink or not UTF-8. Read only. Line endings are kept as they are."""
    out: dict[str, str] = {}
    root = repo_dir().resolve()
    for path in paths:
        target = root / path
        try:
            target.resolve().relative_to(root)
        except (OSError, ValueError):
            raise hs.HotfixError(f"{path} is not inside the repository") from None
        if target.is_symlink() or not target.is_file():
            raise hs.HotfixError(f"{path} does not exist in the code (a hotfix modifies existing files only)")
        if target.stat().st_size > hs.MAX_SOURCE_BYTES:
            raise hs.HotfixError(f"{path} is larger than {hs.MAX_SOURCE_BYTES} bytes")
        try:
            out[path] = target.read_bytes().decode("utf-8")
        except UnicodeDecodeError:
            raise hs.HotfixError(f"{path} is not UTF-8 text") from None
    return out


def list_tests() -> tuple[list[str], dict[str, str]]:
    """(the test file names in backend/tests/, {name: text} of each, for the import check). A file that cannot be read as UTF-8 is listed with no text."""
    folder = repo_dir() / "backend" / "tests"
    names: list[str] = []
    texts: dict[str, str] = {}
    for entry in sorted(folder.glob("test_*.py")) if folder.is_dir() else []:
        names.append(entry.name)
        try:
            if entry.stat().st_size <= MAX_TEST_FILE_BYTES:
                texts[entry.name] = entry.read_bytes().decode("utf-8")
        except (OSError, UnicodeDecodeError):
            continue
    return names, texts


def status_path(incident: str) -> Path:
    return fixes_dir() / f"{incident}_status.json"


def read_status(incident: str) -> dict[str, Any] | None:
    """The hotfix's status record (``<id>_status.json``), or None when there is none or it is unreadable. A proposal from before Step 3 has no record: the caller treats it as pending_review."""
    try:
        data = json.loads(status_path(incident).read_bytes().decode("utf-8"))
    except (OSError, ValueError):
        return None
    return data if isinstance(data, dict) else None


def write_status(incident: str, record: Mapping[str, Any]) -> None:
    """Replace the status record (atomically, inside fixes_dir only). No ``.rev`` copy: the record carries its own history."""
    write_text(status_path(incident), json.dumps(record, indent=2, sort_keys=True, default=str) + "\n", keep_previous=False)


def patch_sha(incident: str) -> str | None:
    """The short hash (hotfix_support.sha16) of the stored patch file, or None when there is none. It is what propose_hotfix recorded, so a patch edited afterwards is detected."""
    try:
        return hs.sha16(patch_path(incident).read_bytes().decode("utf-8"))
    except (OSError, UnicodeDecodeError):
        return None


def hotfix_state(incident: str) -> dict[str, Any] | None:
    """
    The hotfix for ``incident`` as one dict {status, history, ...}, or None when there is no patch and report for it. A proposal made before Step 3 has no status record: it is pending_review.
    ``patch_changed`` is True when the patch file no longer matches the hash recorded at proposal time (it must not be approved or committed then).
    """
    if not (patch_path(incident).is_file() and report_path(incident).is_file()):
        return None
    record = read_status(incident) or {"incident_id": incident, "status": "pending_review", "history": [], "legacy": True}
    recorded = record.get("diff_sha")
    return {**record, "patch_changed": bool(recorded) and recorded != patch_sha(incident)}


def advance_status(incident: str, status: str, by: str, at: str, **fields: Any) -> dict[str, Any]:
    """
    Move the hotfix to ``status`` (a history entry is appended, ``fields`` are merged into the record) and return the record as it was BEFORE, so the caller can ``write_status`` it back when
    the audit row cannot be written (no audit, no change). Raises HotfixError when there is no hotfix. A proposal from before Step 3 gets a proper record here (its diff hash is taken from the file).
    """
    state = hotfix_state(incident)
    if state is None:
        raise hs.HotfixError(f"there is no hotfix for incident {incident}")
    before = {k: v for k, v in state.items() if k not in ("patch_changed", "legacy")}
    before.setdefault("diff_sha", patch_sha(incident))
    write_status(incident, {**before, **fields, "status": status, "history": [*before.get("history", []), {"status": status, "by": by, "at": at}]})
    return before


def note_sandbox(incident: str, result: Mapping[str, Any]) -> None:
    """Record the LAST sandbox run on the hotfix (scope, verdict, the hash of the patch that was tested) without changing its status. The COO's approval reads it. Never raises."""
    try:
        state = hotfix_state(incident)
        if state is not None:
            record = {k: v for k, v in state.items() if k not in ("patch_changed", "legacy")}
            record.setdefault("diff_sha", patch_sha(incident))
            write_status(incident, {**record, "sandbox": dict(result)})
    except (OSError, hs.HotfixError):
        return


def write_text(path: Path, text: str, keep_previous: bool = True) -> None:
    """Write ``text`` to ``path`` (inside fixes_dir only: anything else raises) via a temporary file and an atomic replace. An existing file is kept as ``<name>.rev<N>`` first (unless ``keep_previous`` is False)."""
    folder = fixes_dir().resolve()
    target = path.resolve()
    if target.parent != folder:
        raise hs.HotfixError("refusing to write outside the emergency_fixes directory")
    folder.mkdir(parents=True, exist_ok=True)
    if target.exists() and keep_previous:
        number = 1
        while target.with_name(f"{target.name}.rev{number}").exists():
            number += 1
        target.replace(target.with_name(f"{target.name}.rev{number}"))
    scratch = target.with_name(target.name + ".tmp")
    scratch.write_bytes(text.encode("utf-8"))  # bytes, so the file's own line endings are kept exactly
    scratch.replace(target)


def remove_files(*paths: Path) -> None:
    """Delete the given files if they are directly inside fixes_dir (the undo of a proposal whose audit row could not be written). Never raises."""
    folder = fixes_dir().resolve()
    for path in paths:
        try:
            if path.resolve().parent == folder:
                path.unlink(missing_ok=True)
        except OSError:
            continue


_IGNORE = shutil.ignore_patterns("__pycache__", "*.pyc", "*.log", ".env", ".env.*", "venv", ".venv", "node_modules", ".git", "emergency_fixes", ".pytest_cache", "*.tmp")


def make_sandbox(incident: str, patched: Mapping[str, str]) -> Path:
    """
    A throw-away copy of the code inside backend/emergency_fixes/<incident>_sandbox_<pid>/ with ``patched`` ({repo path: new text}) written over the copies. The REAL files are never touched. Secret files
    are not copied (.env*, except .env.example). Returns the sandbox root, laid out like the repository: <root>/backend/{app,tests,scripts}. Raises on a copy failure (the caller removes the half-made copy).
    """
    root = fixes_dir() / f"{incident}_sandbox_{os.getpid()}"
    if root.exists():
        shutil.rmtree(root, ignore_errors=True)
    (root / "tmp").mkdir(parents=True)
    source = repo_dir()
    for folder in COPY_DIRS:
        if (source / folder).is_dir():
            shutil.copytree(source / folder, root / folder, ignore=_IGNORE, symlinks=False)
    for name in COPY_FILES:
        if (source / name).is_file():
            (root / name).parent.mkdir(parents=True, exist_ok=True)
            shutil.copyfile(source / name, root / name)
    for path, text in patched.items():
        target = root / path
        if root.resolve() not in target.resolve().parents or not target.is_file():  # inside the copy, and over a file the copy already holds
            raise hs.HotfixError("refusing to write a patched file outside the sandbox")
        target.write_bytes(text.encode("utf-8"))
    return root


def remove_sandbox(root: Path | None) -> None:
    """Delete a sandbox directory (only a ``*_sandbox_*`` directory directly inside fixes_dir). Never raises."""
    try:
        if root is not None and root.resolve().parent == fixes_dir().resolve() and "_sandbox_" in root.name:
            shutil.rmtree(root, ignore_errors=True)
    except OSError:
        return


def child_environment() -> dict[str, str]:
    """The child's whole environment: NOTHING inherited. On Windows only SYSTEMROOT (Python needs it to start); no PATH, no API key, no database URL, no PYTHONPATH."""
    env = {"PYTHONIOENCODING": "utf-8", "PYTHONDONTWRITEBYTECODE": "1", "PYTHONHASHSEED": "0", "NO_COLOR": "1"}
    if os.name == "nt":
        env["SYSTEMROOT"] = os.environ.get("SYSTEMROOT", r"C:\Windows")
    return env


def run_child(root: Path, args: list[str], timeout: float) -> dict[str, Any]:
    """
    Run sandbox_runner.py in its own process: ``python -I <trusted runner> <root> <args...>``, empty environment, no stdin, cwd inside the sandbox, output to a FILE in the sandbox. Returns
    {exit_code, timed_out, output (the last OUTPUT_TAIL_BYTES, decoded), output_truncated, seconds, started: bool}. ``started`` is False when the process could not be launched at all.
    A timeout kills the process (and, on Windows, its tree) and is reported, never raised. Only one run at a time: a second caller waits.
    """
    out_file = root / "tmp" / "child_output.txt"
    command = [sys.executable, "-I", str(runner_path()), str(root), *args]
    started = time.monotonic()
    timed_out, code = False, None
    with _RUN_LOCK:
        try:
            with open(out_file, "wb") as sink:
                process = subprocess.Popen(command, stdin=subprocess.DEVNULL, stdout=sink, stderr=subprocess.STDOUT, env=child_environment(), cwd=str(root / "backend"),
                                           creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
                try:
                    code = process.wait(timeout=timeout)
                except subprocess.TimeoutExpired:
                    timed_out = True
                    _kill_tree(process)
                    code = None
        except OSError:
            return {"exit_code": None, "timed_out": False, "output": "", "output_truncated": False, "seconds": 0.0, "started": False}
    size = out_file.stat().st_size if out_file.exists() else 0
    with open(out_file, "rb") as source:
        if size > OUTPUT_TAIL_BYTES:
            source.seek(size - OUTPUT_TAIL_BYTES)
        raw = source.read()
    return {"exit_code": code, "timed_out": timed_out, "output": raw.decode("utf-8", "replace").replace("\r\n", "\n"), "output_truncated": size > OUTPUT_TAIL_BYTES, "seconds": round(time.monotonic() - started, 1), "started": True}


def _kill_tree(process: subprocess.Popen) -> None:
    """Stop a timed-out child and anything it started. taskkill /T on Windows, a plain kill elsewhere; never raises."""
    try:
        if os.name == "nt":
            subprocess.run(["taskkill", "/F", "/T", "/PID", str(process.pid)], capture_output=True, timeout=20, check=False)
        process.kill()
        process.wait(timeout=20)
    except Exception:  # noqa: BLE001 - the process may already be gone
        try:
            process.kill()
        except Exception:  # noqa: BLE001
            pass
