"""
The tool router (Phase 6.6): the only place in the backend that can change anything outside the database.

WHAT IT CAN DO. Four tools, nothing else:
    mock_generate_image(prompt)                                  a placeholder image URL (no network, no model)
    github_create_branch(owner, repo, branch_name)               a new branch off the default branch
    github_write_file(owner, repo, branch, path, content, msg)   create or overwrite ONE file on that branch
    github_open_pr(owner, repo, branch, title, body)             open a pull request into the default branch

WHAT IT CAN NEVER DO. There is no merge tool, no delete tool, no force push, no tag or release, no workflow dispatch, no
shell and no way to write to the default branch. A pull request is a proposal: a human merges it (or does not), and CI
(.github/workflows/pr-check.yml) checks that it builds first. So the worst an approved plan can do is open a pull request.

THE SAFETY RULES LIVE HERE, in code, whatever an agent or a caller passes in:
  * THE REPOSITORY IS FIXED BY THE SERVER. Every tool refuses any owner/repo other than ``ALLOWED_REPO`` (GITHUB_OWNER and
    GITHUB_REPO, defaulting to this project), so a prompt-injected plan cannot point the token at someone else's repository.
  * Branches must start with ``agent/`` and may not be the default branch (checked again here, not only in the plan). ONE narrow, opt-in exception (B-073 Part 3, ``doc_sync=True``): the
    documentation automator's branch ``docs/auto-sync-pr-<number>`` (digits only, exact match), which may then carry ONLY the two documentation files (DOC_SYNC_FILES) and, for those two files
    alone, a larger size limit (DOC_SYNC_MAX_FILE_BYTES). Without ``doc_sync=True`` nothing changes: such a branch is refused like any other that is not under ``agent/``.
  * Paths go through the same protected-file rules as the plan validator (execution_plan.check_path), and content through
    its secret and size checks.
  * The token is read from GITHUB_PAT at call time and never logged, returned or put in an error message.
  * Every tool returns a ToolResult and NEVER raises: a failure is a result with ok=False and a short, safe message.

The tools talk to the GitHub REST API with ``requests`` (a short timeout on every call, no retries: a failed step is
reported, not repeated, so an approval can never be applied twice by accident).
"""

from __future__ import annotations

import base64
import logging
import os
import re
from dataclasses import dataclass, field
from typing import Any
from urllib.parse import quote, quote_plus

import requests

from app.agents import execution_plan as plan_rules

logger = logging.getLogger(__name__)

API = "https://api.github.com"
TIMEOUT_SECONDS = 20
USER_AGENT = "century-aqua-ai-tool-router"
DEFAULT_OWNER = "JoeNgCheeWai"
DEFAULT_REPO = "century-aqua-ai"
_OWNER_REPO = re.compile(r"^[A-Za-z0-9._-]{1,100}$")


def allowed_repo() -> tuple[str, str]:
    """The ONE repository the tools may touch (read at call time so a deploy-time variable change takes effect)."""
    return (os.getenv("GITHUB_OWNER", "").strip() or DEFAULT_OWNER, os.getenv("GITHUB_REPO", "").strip() or DEFAULT_REPO)


@dataclass
class ToolResult:
    ok: bool
    tool: str
    message: str = ""
    data: dict[str, Any] = field(default_factory=dict)

    def as_dict(self) -> dict[str, Any]:
        return {"ok": self.ok, "tool": self.tool, "message": self.message, **self.data}


def _fail(tool: str, message: str) -> ToolResult:
    return ToolResult(False, tool, message)


TOKEN_ENV = "GITHUB_PAT"
_warned_alias = False


def token_name() -> str | None:
    """
    The NAME of the environment variable the GitHub token is set under (never its value), or None.

    The documented name is GITHUB_PAT. Environment variable names are case-sensitive on Linux (Render), so a token entered as ``GitHub_Pat``
    used to be invisible: the CTO's file reader answered "not set" with a perfectly good token on the server. A different CASING of the same
    name is now accepted. GITHUB_PAT wins when it is present at all, even if empty, so an explicit empty value still means "not configured".
    """
    global _warned_alias
    if TOKEN_ENV in os.environ:
        return TOKEN_ENV if os.environ[TOKEN_ENV].strip() else None
    for name, value in os.environ.items():
        if name.upper() == TOKEN_ENV and value.strip():
            if not _warned_alias:
                _warned_alias = True
                logger.warning("tools: the GitHub token is set as '%s'; the documented name is %s. Accepted, but rename it to match render.yaml.", name, TOKEN_ENV)
            return name
    return None


def _token() -> str:
    name = token_name()
    return os.environ.get(name, "").strip() if name else ""


def configured() -> bool:
    return token_name() is not None


def _headers() -> dict[str, str]:
    return {
        "Authorization": f"Bearer {_token()}",
        "Accept": "application/vnd.github+json",
        "X-GitHub-Api-Version": "2022-11-28",
        "User-Agent": USER_AGENT,
    }


def _repo_problem(owner: Any, repo: Any) -> str | None:
    if not (isinstance(owner, str) and isinstance(repo, str) and _OWNER_REPO.match(owner) and _OWNER_REPO.match(repo)):
        return "the repository owner or name is not valid"
    if (owner.lower(), repo.lower()) != tuple(x.lower() for x in allowed_repo()):
        return "this repository is not allowed: the tools only work on the project's own repository"
    return None


DOC_SYNC_PREFIX = "docs/auto-sync-pr-"  # the documentation automator's branch (doc_automator.OWN_BRANCH_PREFIX): this prefix plus the original PR number
DOC_SYNC_FILES = ("SYSTEM_MANUAL.md", "docs/BACKLOG.md")  # the ONLY files a doc_sync write may name (an exact match, after check_path's protected-file rules)
DOC_SYNC_MAX_FILE_BYTES = 400_000  # the largest a doc_sync file may be (SYSTEM_MANUAL.md is about 190 KB). Every other write keeps plan_rules.MAX_FILE_BYTES
_DOC_SYNC_NUMBER = re.compile(r"[0-9]{1,9}")  # ASCII digits only, at most nine, matched with fullmatch (so no trailing newline, no suffix, no Unicode digit)


def is_doc_sync_branch(branch: Any) -> bool:
    """True only for exactly ``docs/auto-sync-pr-<1 to 9 ASCII digits>``. ``docs/auto-sync-pr-12-x``, ``docs/auto-sync-pr-`` and ``main`` are all False. Pure."""
    return isinstance(branch, str) and branch.startswith(DOC_SYNC_PREFIX) and _DOC_SYNC_NUMBER.fullmatch(branch[len(DOC_SYNC_PREFIX):]) is not None


def _branch_problem(branch: Any, default_branch: str = "main", doc_sync: bool = False) -> str | None:
    if doc_sync:  # the one opt-in exception: ONLY the documentation branch is allowed, and an agent/ branch is not (the two rule sets never mix)
        if not is_doc_sync_branch(branch) or branch.lower() == default_branch.lower():
            return "that branch name is not allowed"
        return None
    if not isinstance(branch, str) or not branch.startswith(plan_rules.BRANCH_PREFIX):
        return f"the branch must start with {plan_rules.BRANCH_PREFIX}"
    try:
        normal = plan_rules.clean_branch(branch)  # raises PlanError for a name with nothing usable in it (for example "agent/")
    except plan_rules.PlanError:
        return "that branch name is not allowed"
    # Exactly the cleaned form is required: a name that cleaning would change (capitals, spaces, "..") is refused, not repaired.
    if branch.lower() == default_branch.lower() or normal != branch:
        return "that branch name is not allowed"
    return None


def _api_error(response: requests.Response) -> str:
    """A short, safe reason from a failed GitHub call (status and GitHub's own message, never headers or the token)."""
    try:
        text = str(response.json().get("message", ""))[:160]
    except Exception:
        text = ""
    hint = {
        401: "the token was refused (expired or wrong)",
        403: "the token may lack permission for this action, or a rate limit was hit",
        404: "not found, or the token cannot see this repository",
        409: "a conflict (for example the file or branch changed)",
        422: "GitHub refused the request (for example the branch already exists, or there is nothing to compare)",
    }.get(response.status_code, "GitHub returned an error")
    return f"GitHub {response.status_code}: {hint}" + (f" ({text})" if text else "")


def _call(tool: str, method: str, path: str, **kwargs: Any) -> tuple[requests.Response | None, ToolResult | None]:
    """One GitHub request. Returns (response, None) or (None, a failed ToolResult). Never raises."""
    if not configured():
        return None, _fail(tool, "GITHUB_PAT is not set on this server")
    try:
        return requests.request(method, f"{API}{path}", headers=_headers(), timeout=TIMEOUT_SECONDS, **kwargs), None
    except requests.Timeout:
        return None, _fail(tool, "GitHub did not answer in time")
    except requests.RequestException as exc:
        logger.error("tools: %s could not reach GitHub (%s)", tool, type(exc).__name__)
        return None, _fail(tool, "could not reach GitHub")


# ------------------------------------------------------------------------------------------------ tool 1: mock image
MOCKUP_BASE = "https://placehold.co/800x600/1a1a2e/00ffff"


def mock_generate_image(prompt: str) -> str:
    """
    A placeholder image URL standing in for a real image generator, so the workflow can be proven end to end with no model
    and no network call. The prompt becomes the label on the image (cleaned and shortened); nothing is generated or fetched.
    """
    words = re.sub(r"[^A-Za-z0-9 ]+", " ", prompt if isinstance(prompt, str) else "").split()
    label = " ".join(words[:6]) or "Mockup"
    return f"{MOCKUP_BASE}?text={quote_plus('CMO ' + label)}"


# ------------------------------------------------------------------------------------------------ tool: read a file (read-only)
MAX_READ_BYTES = 60_000  # the size of ONE CHUNK, not a ceiling on the file: a longer file is read in chunks (offset), so one tool result never drowns the model
CUT_OFF_MARK = "[... file cut off here:"  # appended to a chunk that is NOT the end of the file: such a chunk alone is NOT a full read
END_MARK = "[... end of file:"  # appended to the LAST chunk of a file read with an offset, so the reader can tell the file is complete
CHUNK_INFO = re.compile(r"bytes (\d+)-(\d+) of (\d+)")  # the machine-readable range every marker carries: start-end of total
_REF_OK = re.compile(r"^[A-Za-z0-9._/-]{1,100}$")

# How the model is offered the tool (Anthropic's tool format). The CTO is offered ONLY this tool.
READ_TOOL_NAME = "github_read_file"
READ_TOOL_SPEC: dict[str, Any] = {
    "name": READ_TOOL_NAME,
    "description": (
        "Read ONE file from the Century Aqua project's own repository and get back its text. It only reads: it changes nothing, "
        "needs no approval, and you may call it any time. Use it to look at code before you advise on it, and ALWAYS before you "
        "propose a change to an existing file. Secret files (environment files, keys) cannot be read. A missing file or a "
        "folder returns a short ERROR line instead of text."
    ),
    "input_schema": {
        "type": "object",
        "properties": {
            "file_path": {"type": "string", "description": "The file's path from the repository root, for example frontend/src/components/mc/AgentChat.tsx"},
            "branch": {"type": "string", "description": "The branch to read. Leave it out for main, which is the branch a change is made from."},
            "offset": {"type": "integer", "description": "Byte offset to continue a long file from. Leave it out for the start. A long file comes back in chunks: when a chunk ends with 'file cut off here', call again with the offset it names until the file ends. A file counts as read only when you have read all of it."},
        },
        "required": ["file_path"],
    },
}


def github_read_file(file_path: str, branch: str = "main") -> str:
    """The first chunk of a file (the whole file when it fits in one chunk). See _read_file for every guard; github_read_file_chunk continues from an offset."""
    return _read_file(file_path, branch, 0)


def _read_file(file_path: str, branch: str, offset: int) -> str:
    """
    READ ONE FILE from the project's own repository and return its text. This is the CTO's eyes. It is read-only and safe:
    it changes nothing, so it needs no authorization request.

    Returns the file's text, or, when it cannot, a short plain error string that begins with "ERROR:" (for example
    "ERROR: File not found: ..."). It never raises and never returns anything but a string.

    Guards, all in code: the repository is fixed by the server (GITHUB_OWNER / GITHUB_REPO, never a caller's argument); the
    path must be a clean relative path, and anything that holds a SECRET (env files, keys, credentials, the .git folder) is
    refused by name, and anything inside an ordinary file that looks like a key or token is replaced by a marker, so a read
    does not put a secret in front of the model, a log or a stored answer (a pattern check: an unusual format is not caught);
    the branch name is checked; a folder, a binary file or a very large file is reported, not dumped. The token (GITHUB_PAT)
    is read at call time and never appears in a result or a log line.
    """
    tool = "github_read_file"
    try:
        owner, repo = allowed_repo()
        if not isinstance(branch, str) or not _REF_OK.match(branch) or ".." in branch or branch.startswith(("/", "-")):
            return "ERROR: that branch name is not valid"
        try:
            path = plan_rules.check_path_for_read(file_path)
        except plan_rules.PlanError as exc:
            return f"ERROR: {exc}"
        if not configured():
            return "ERROR: GITHUB_PAT is not set on this server, so no file can be read"
        url = f"{API}/repos/{owner}/{repo}/contents/{quote(path, safe='/')}"
        try:
            # The raw media type returns the file's own text instead of JSON with base64. A folder still answers with JSON.
            response = requests.request(
                "GET", url, params={"ref": branch}, timeout=TIMEOUT_SECONDS,
                headers={**_headers(), "Accept": "application/vnd.github.v3.raw"},
            )
        except requests.Timeout:
            return "ERROR: GitHub did not answer in time"
        except requests.RequestException as exc:
            logger.error("tools: %s could not reach GitHub (%s)", tool, type(exc).__name__)
            return "ERROR: could not reach GitHub"
        if response.status_code == 404:
            return f"ERROR: File not found: {path} (on branch {branch})"
        if response.status_code != 200:
            return "ERROR: " + _api_error(response)
        if "json" in str(response.headers.get("Content-Type", "")).lower():  # a folder (or a submodule) answers with JSON
            return f"ERROR: {path} is a folder, not a file. Read a specific file inside it."
        raw = response.content or b""
        if b"\x00" in raw[:8000]:
            return f"ERROR: {path} is a binary file and cannot be read as text"
        return _chunk_of(raw, offset)
    except Exception as exc:  # a read tool must never take the app down
        logger.error("tools: %s failed (%s)", tool, type(exc).__name__)
        return "ERROR: the file could not be read"


def _chunk_end(raw: bytes, start: int) -> int:
    """Where the chunk that begins at ``start`` ends: at most MAX_READ_BYTES on, pulled back to the last newline (so a line, and any secret on it, is never split)
    or, with no newline in the window, to a UTF-8 character boundary (so a character is never split). Always > start when start < len(raw)."""
    end = min(len(raw), start + MAX_READ_BYTES)
    if end >= len(raw):
        return len(raw)
    newline = raw.rfind(b"\n", start, end)
    if newline > start:
        return newline + 1
    while end > start + 1 and (raw[end] & 0xC0) == 0x80:  # raw[end] is a continuation byte: it would start in the middle of a character
        end -= 1
    return end


def _chunk_of(raw: bytes, offset: int) -> str:
    """One chunk of the file as redacted text. A file that fits in one chunk is returned bare (exactly as before). Otherwise the chunk ends with a marker that carries
    its byte range: CUT_OFF_MARK when more follows (with the offset to ask for next), END_MARK when it is the last chunk of a file read in parts."""
    total = len(raw)
    if offset < 0 or offset > total or (offset == total and total > 0):
        return f"ERROR: offset {offset} is outside the file (it is {total:,} bytes)"
    end = _chunk_end(raw, offset)
    text = plan_rules.redact_secrets(raw[offset:end].decode("utf-8", errors="replace"))
    if end < total:
        return text + f"\n\n{CUT_OFF_MARK} bytes {offset}-{end} of {total}. This is NOT the whole file: call github_read_file again with offset={end} to read the next part.]"
    if offset > 0:
        return text + f"\n\n{END_MARK} bytes {offset}-{end} of {total}. That was the last part.]"
    return text


def split_chunk(text: str) -> tuple[str, int, int, int, bool] | None:
    """(body, start, end, total, is_last) for a chunk that carries a range marker, or None for a bare (whole-file) result or an error. Pure."""
    for mark, last in ((CUT_OFF_MARK, False), (END_MARK, True)):
        at = text.rfind("\n\n" + mark)
        if at >= 0:
            found = CHUNK_INFO.search(text, at)
            if found:
                start, end, total = (int(g) for g in found.groups())
                return text[:at], start, end, total, last
    return None


def github_read_file_chunk(file_path: str, branch: str = "main", offset: int = 0) -> str:
    """The same read as github_read_file (same guards, same redaction), starting at byte ``offset``. This is how a file of any size is read completely, chunk by chunk."""
    return _read_file(file_path, branch, offset if isinstance(offset, int) and not isinstance(offset, bool) else 0)


def github_file_status(file_path: str) -> str:
    """
    Does ``file_path`` exist on the repository's default branch? Returns "exists", "missing" or "unknown" (it could not be
    checked: no token, a network problem, an unclean path). Read-only. Used by the CTO to tell a NEW file (fine to create) from an
    EXISTING file it must have read first. "unknown" is never treated as "missing": the caller fails closed.
    """
    try:
        path = plan_rules.check_path_for_read(file_path)
    except plan_rules.PlanError:
        return "unknown"
    try:
        owner, repo = allowed_repo()
        response, failure = _call("github_file_status", "GET", f"/repos/{owner}/{repo}/contents/{quote(path, safe='/')}")
        if failure or response is None:
            return "unknown"
        if response.status_code == 200:
            return "exists"
        return "missing" if response.status_code == 404 else "unknown"
    except Exception:
        return "unknown"


# ------------------------------------------------------------------------------------------------ GitHub helpers
def _default_branch(tool: str, owner: str, repo: str) -> tuple[str | None, ToolResult | None]:
    response, failure = _call(tool, "GET", f"/repos/{owner}/{repo}")
    if failure:
        return None, failure
    if response.status_code != 200:
        return None, _fail(tool, _api_error(response))
    try:
        return str(response.json()["default_branch"]), None
    except Exception:
        return None, _fail(tool, "GitHub's reply did not say which branch is the default")


# ------------------------------------------------------------------------------------------------ tool 2: branch
def github_create_branch(repo_owner: str, repo_name: str, branch_name: str, *, doc_sync: bool = False) -> ToolResult:
    """Create ``branch_name`` (must start with agent/, or with ``doc_sync=True`` be exactly docs/auto-sync-pr-<n>) from the tip of the default branch."""
    tool = "github_create_branch"
    problem = _repo_problem(repo_owner, repo_name) or _branch_problem(branch_name, doc_sync=doc_sync)
    if problem:
        return _fail(tool, problem)
    default, failure = _default_branch(tool, repo_owner, repo_name)
    if failure:
        return failure
    if branch_name.lower() == default.lower():
        return _fail(tool, "that branch name is not allowed")
    response, failure = _call(tool, "GET", f"/repos/{repo_owner}/{repo_name}/git/ref/heads/{quote(default, safe='/')}")
    if failure:
        return failure
    if response.status_code != 200:
        return _fail(tool, _api_error(response))
    try:
        sha = str(response.json()["object"]["sha"])
    except Exception:
        return _fail(tool, "GitHub's reply did not include the default branch's commit")
    response, failure = _call(tool, "POST", f"/repos/{repo_owner}/{repo_name}/git/refs", json={"ref": f"refs/heads/{branch_name}", "sha": sha})
    if failure:
        return failure
    if response.status_code != 201:
        return _fail(tool, _api_error(response))
    return ToolResult(True, tool, f"created branch {branch_name} from {default}", {"branch": branch_name, "base": default, "sha": sha})


# ------------------------------------------------------------------------------------------------ tool 3: write a file
def github_write_file(repo_owner: str, repo_name: str, branch: str, file_path: str, content: str, commit_message: str, *, doc_sync: bool = False, max_bytes: int | None = None) -> ToolResult:
    """
    Create or overwrite ONE file on ``branch`` with ``content`` (the COMPLETE new text) as one commit. It overwrites: it
    does not merge with what is there. Protected files, secrets, oversized content and any branch not under agent/ are
    refused here, whatever the caller says.

    ``doc_sync=True`` (the documentation automator only) swaps the branch rule for docs/auto-sync-pr-<n> and allows ONLY SYSTEM_MANUAL.md and docs/BACKLOG.md, after the protected-file rules.
    ``max_bytes`` raises the size limit above plan_rules.MAX_FILE_BYTES ONLY for such a write (never above DOC_SYNC_MAX_FILE_BYTES); anywhere else a larger value is refused, not honoured.
    """
    tool = "github_write_file"
    problem = _repo_problem(repo_owner, repo_name) or _branch_problem(branch, doc_sync=doc_sync)
    if problem:
        return _fail(tool, problem)
    limit = plan_rules.MAX_FILE_BYTES if max_bytes is None else max_bytes
    if not isinstance(limit, int) or isinstance(limit, bool) or limit < 1 or (limit > plan_rules.MAX_FILE_BYTES and not doc_sync) or limit > DOC_SYNC_MAX_FILE_BYTES:
        return _fail(tool, "that size limit is not allowed here")
    try:
        path = plan_rules.check_path(file_path)
        if doc_sync and path not in DOC_SYNC_FILES:
            raise plan_rules.PlanError(f"{path}: only {' and '.join(DOC_SYNC_FILES)} may be written on a documentation branch")
        if limit > plan_rules.MAX_FILE_BYTES and path not in DOC_SYNC_FILES:
            raise plan_rules.PlanError(f"{path}: a larger size limit is only for the two documentation files")
        text = plan_rules.check_content(path, content, limit)
    except plan_rules.PlanError as exc:
        return _fail(tool, str(exc))
    message = " ".join(str(commit_message or "").split())[: plan_rules.MAX_COMMIT_CHARS] or f"Update {path}"
    url = f"/repos/{repo_owner}/{repo_name}/contents/{quote(path, safe='/')}"
    existing, failure = _call(tool, "GET", url, params={"ref": branch})
    if failure:
        return failure
    body: dict[str, Any] = {"message": message, "content": base64.b64encode(text.encode("utf-8")).decode("ascii"), "branch": branch}
    if existing.status_code == 200:
        try:
            body["sha"] = str(existing.json()["sha"])  # needed to overwrite a file that already exists
        except Exception:
            return _fail(tool, "GitHub's reply did not include the existing file's version")
    elif existing.status_code != 404:
        return _fail(tool, _api_error(existing))
    response, failure = _call(tool, "PUT", url, json=body)
    if failure:
        return failure
    if response.status_code not in (200, 201):
        return _fail(tool, _api_error(response))
    created = response.status_code == 201
    try:
        commit_sha = str(response.json()["commit"]["sha"])
    except Exception:
        commit_sha = ""
    return ToolResult(True, tool, f"{'created' if created else 'updated'} {path}", {"path": path, "created": created, "commit_sha": commit_sha})



# ------------------------------------------------------------------------------------------------ tool 4: open a PR
def github_open_pr(repo_owner: str, repo_name: str, branch: str, title: str, body: str, *, doc_sync: bool = False) -> ToolResult:
    """Open a pull request from ``branch`` into the default branch (``doc_sync=True``: from a docs/auto-sync-pr-<n> branch). It is never merged by this code."""
    tool = "github_open_pr"
    problem = _repo_problem(repo_owner, repo_name) or _branch_problem(branch, doc_sync=doc_sync)
    if problem:
        return _fail(tool, problem)
    clean_title = " ".join(str(title or "").split())[: plan_rules.MAX_TITLE_CHARS]
    if not clean_title:
        return _fail(tool, "the pull request needs a title")
    default, failure = _default_branch(tool, repo_owner, repo_name)
    if failure:
        return failure
    payload = {"title": clean_title, "head": branch, "base": default, "body": str(body or "")[: plan_rules.MAX_BODY_CHARS + 500]}
    response, failure = _call(tool, "POST", f"/repos/{repo_owner}/{repo_name}/pulls", json=payload)
    if failure:
        return failure
    if response.status_code != 201:
        return _fail(tool, _api_error(response))
    try:
        data = response.json()
        url, number = str(data["html_url"]), int(data["number"])
    except Exception:
        return _fail(tool, "GitHub opened the pull request but its reply was unreadable; check the repository")
    return ToolResult(True, tool, f"opened pull request #{number}", {"pr_url": url, "pr_number": number, "base": default, "branch": branch})


# ------------------------------------------------------------------------------------------------ the sequential runner
def run_execution_plan(plan: dict[str, Any], pr_footer: str = "") -> dict[str, Any]:
    """
    Run a plan in order: create branch, write every file, open the pull request. STOPS AT THE FIRST FAILURE (nothing after
    a failed step runs) and says exactly which steps finished, so a human can see what exists on GitHub. The plan is
    validated AGAIN here from scratch, so a stored copy that was edited in the database is not trusted. Never raises.

    Returns {"status": "succeeded" | "failed" | "refused" | "unconfigured", "steps": [...], "pr_url": str | None,
             "branch": str | None, "error": str | None}.
    """
    clean, findings = plan_rules.normalize_execution_plan(plan)
    if clean is None:
        return {"status": "refused", "steps": [], "pr_url": None, "branch": None, "error": "; ".join(findings) or "no plan"}
    if not configured():
        return {"status": "unconfigured", "steps": [], "pr_url": None, "branch": clean["branch_name"], "error": "GITHUB_PAT is not set on the backend"}
    owner, repo = allowed_repo()
    steps: list[dict[str, Any]] = []

    def record(result: ToolResult) -> bool:
        steps.append({"tool": result.tool, "ok": result.ok, "message": result.message})
        return result.ok

    def stop(error: str) -> dict[str, Any]:
        return {"status": "failed", "steps": steps, "pr_url": None, "branch": clean["branch_name"], "error": error}

    created = github_create_branch(owner, repo, clean["branch_name"])
    if not record(created):
        return stop(created.message)
    for item in clean["files_to_update"]:
        written = github_write_file(owner, repo, clean["branch_name"], item["path"], item["content"], item["commit_message"])
        if not record(written):
            return stop(f"{item['path']}: {written.message}")
    # The footer (who approved, and which audit entry) is added after validation so a long body cannot push it out.
    body = (clean["pr_body"] + ("\n\n---\n" + pr_footer if pr_footer else ""))[: plan_rules.MAX_BODY_CHARS + 500]
    opened = github_open_pr(owner, repo, clean["branch_name"], clean["pr_title"], body)
    if not record(opened):
        return stop(opened.message)
    return {"status": "succeeded", "steps": steps, "pr_url": opened.data["pr_url"], "branch": clean["branch_name"], "error": None}


TOOLS = {
    "mock_generate_image": mock_generate_image,
    "github_create_branch": github_create_branch,
    "github_write_file": github_write_file,
    "github_open_pr": github_open_pr,
    "github_read_file": github_read_file,  # read-only: changes nothing, so it needs no authorization (the CTO's eyes)
}

