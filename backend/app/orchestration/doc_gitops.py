"""
THE DOCUMENTATION AUTOMATOR, PART 3 (backlog B-073): the GitOps step. An APPROVED draft becomes a branch ``docs/auto-sync-pr-<n>``, one commit per changed document and a pull request into the default
branch. Nothing here merges anything: a person reviews and merges the pull request.

THIS MODULE HOLDS THE GITHUB SEQUENCE AND THE PURE TEXT LOGIC; orchestration/doc_automator.py holds the audit row, the draft's status and the background task. It imports nothing from doc_automator (that
module imports this one) and nothing from the RAG, so it needs no database and no model.

THE SEQUENCE (``run_gitops``, blocking: the caller runs it in a thread). NOTHING IS WRITTEN UNTIL THE TEXT IS READY, so a draft that cannot be applied leaves no stray branch:
  1. read the default branch's tip, then BOTH documents exactly as they are at THAT commit (raw bytes, not the CTO's redacted reader: a redacted copy must never be committed)
  2. apply the draft's additions (``apply_changes``): every anchor is checked against the real file, an anchor that is missing or matches more than one heading refuses the whole draft, and the result
     is checked to be ADDITIONS ONLY (every original line is still there, in order)
  3. create ``docs/auto-sync-pr-<n>`` from the default branch (it must still be the commit that was read, or the run stops: the files would be stale)
  4. write each changed document (tools.github_write_file, ``doc_sync=True``), then open the pull request (tools.github_open_pr, ``doc_sync=True``)
The first failure STOPS the run with a GitOpsError (the step and a short, safe message, never a token): nothing after it runs and nothing is retried.

THE GITHUB WRITES ARE NOT DONE HERE. They go through the existing helpers in agents/tools.py and the token GITHUB_PAT: no new token. Those helpers decide what may be written: the repository is fixed by
the server, the branch must be exactly docs/auto-sync-pr-<digits> (``doc_sync=True`` is the one opt-in exception to the agent/ rule), only the two documents may be named, protected files and
secret-looking text are refused, and there is no merge, delete or force-push call at all.

LINE ENDINGS. The files are committed with the line endings they ALREADY have (LF on main), detected per file: a Windows checkout shows CRLF only because of core.autocrlf, and forcing CRLF into the commit
would rewrite every line of both files. A file that mixes the two, or has a lone CR, is refused. ``ensure_crlf`` is a tested normalization utility only: it exists for normalization, but the GitOps
commit path preserves the native LF line endings of the repository (and a CRLF file keeps its CRLF). ``to_newline`` is the general form, and the commit path never changes a file's own newline.
"""

from __future__ import annotations

import logging
import re
from typing import Any
from urllib.parse import quote

import requests

from app.agents import tools

logger = logging.getLogger(__name__)

GITHUB_WEB = "https://github.com"  # the public web address a pull request link is built on (the API host is tools.API)
ALLOWED_FILES = tools.DOC_SYNC_FILES  # SYSTEM_MANUAL.md (repository root) and docs/BACKLOG.md: the same two files doc_automator.ALLOWED_FILES names
GITHUB_TIMEOUT_SECONDS = 20.0
MAX_QUOTED_CHARS, MAX_BODY_CHARS = 1500, 6000
COMMIT_MESSAGE = PR_TITLE = "docs: auto-sync documentation for PR #{n}"
_HEADING = re.compile(r"^ {0,3}(#{1,6})[ \t]+(.*?)(?:[ \t]+#+)?[ \t]*$")
_FENCE = re.compile(r"^ {0,3}(```|~~~)")
_LEADING_SYMBOLS = re.compile(r"^[\W_]+", re.UNICODE)
_BULLET, _NUMBER = re.compile(r"[-*+] "), re.compile(r"\d+[.)] ")


class GitOpsError(Exception):
    """A GitOps step failed. ``step`` names it (tip, read, newlines, anchor, verify, branch, stale_base, write, pull_request); the message is short and safe (never a token, never draft text)."""

    def __init__(self, step: str, message: str) -> None:
        super().__init__(message)
        self.step = step


# ----------------------------------------------------------------------------------------------------------------------- line endings
def to_newline(text: str, newline: str) -> str:
    """``text`` with EVERY line ending (CRLF, a lone CR or LF) replaced by ``newline`` (LF or CRLF). Pure."""
    if not text:
        return text
    return text.replace("\r\n", "\n").replace("\r", "\n").replace("\n", newline)


def ensure_crlf(text: str) -> str:
    """Normalize every line ending (LF, CRLF, a lone CR, any mix) to strict CRLF. Empty text is returned as it is.

    Utility exists for normalization, but the GitOps commit path preserves the native LF line endings of the repository: nothing on that path calls this function.
    """
    return to_newline(text, "\r\n")


def detect_newline(text: str) -> str:
    """The ONE line ending a file uses: CRLF when every line break is CRLF, else LF. A file that mixes them, or has a lone CR, raises GitOpsError (it is refused, not repaired)."""
    crlf = text.count("\r\n")
    lone_lf, lone_cr = text.count("\n") - crlf, text.count("\r") - crlf
    if lone_cr or (crlf and lone_lf):
        raise GitOpsError("newlines", "the file mixes line endings, so it cannot be changed without rewriting lines")
    return "\r\n" if crlf else "\n"


# ----------------------------------------------------------------------------------------------------------------------- applying the additions
def _headings(lines: list[str]) -> list[tuple[int, int, str]]:
    """(line index, level, text) of every markdown heading outside a code fence."""
    found: list[tuple[int, int, str]] = []
    fence = None
    for index, line in enumerate(lines):
        marker = _FENCE.match(line)
        if marker:
            fence = marker.group(1) if fence is None else (None if marker.group(1) == fence else fence)
            continue
        heading = None if fence else _HEADING.match(line)
        if heading:
            found.append((index, len(heading.group(1)), " ".join(heading.group(2).split())))
    return found


def _key(text: str) -> str:
    return _LEADING_SYMBOLS.sub("", text).casefold()


def find_heading(headings: list[tuple[int, int, str]], anchor: Any) -> tuple[int, int, str]:
    """
    The ONE heading the CTO's anchor names, or GitOpsError. Three tiers, each of which must match exactly one heading: the same text; the same text ignoring case and leading symbols (an emoji); a
    heading that STARTS with it ("9.4 Feature flags" for "9.4 Feature flags and kill switches"). No match, or more than one in the first tier that matches, refuses the whole draft.
    """
    want = " ".join(str(anchor or "").lstrip("# ").split())
    if not want:
        raise GitOpsError("anchor", "a change names no section")
    tiers = (lambda t: t == want, lambda t: _key(t) == _key(want), lambda t: bool(_key(want)) and _key(t).startswith(_key(want)))
    for test in tiers:
        hits = [h for h in headings if test(h[2])]
        if len(hits) == 1:
            return hits[0]
        if len(hits) > 1:
            raise GitOpsError("anchor", f"the section {want[:80]!r} matches {len(hits)} headings, so it is ambiguous")
    raise GitOpsError("anchor", f"the section {want[:80]!r} was not found in the file")


def _kind(line: str) -> str | None:
    stripped = line.lstrip()
    return "table" if stripped.startswith("|") else "bullet" if _BULLET.match(stripped) else "number" if _NUMBER.match(stripped) else None


def _apply_one(lines: list[str], change: dict[str, Any]) -> None:
    """Insert ONE addition into ``lines`` (no line terminators) in place. Raises GitOpsError."""
    headings = _headings(lines)
    index, level, _ = find_heading(headings, change.get("section"))
    block = to_newline(str(change.get("text", "")), "\n").strip("\n").split("\n")
    if not any(part.strip() for part in block):
        raise GitOpsError("anchor", "a change has no text")
    operation = change.get("operation")
    if operation == "append_to_section":
        end = next((h[0] for h in headings if h[0] > index and h[1] <= level), len(lines))
        last = next((j for j in range(end - 1, index, -1) if lines[j].strip()), index)  # the last non-blank line of the section (its sub-sections included)
        continues = last > index and _kind(lines[last]) is not None and _kind(lines[last]) == _kind(block[0])  # a list or a table goes on without a blank line
        lines[last + 1:last + 1] = block if continues else ["", *block]
    elif operation == "insert_after_heading":
        at = index + 1
        if at < len(lines) and not lines[at].strip():
            lines[at + 1:at + 1] = [*block, ""]
        else:
            lines[at:at] = ["", *block, ""]
    else:
        raise GitOpsError("anchor", "a change is not an addition")


def _only_additions(before: list[str], after: list[str]) -> bool:
    """True when every line of ``before`` is still in ``after``, in the same order (nothing changed, moved or removed). A greedy subsequence test: exact for this question."""
    position = 0
    for line in after:
        if position < len(before) and line == before[position]:
            position += 1
    return position == len(before)


def apply_changes(original: str, changes: list[dict[str, Any]]) -> str:
    """
    ``original`` with the CTO's additions applied, in the file's OWN line ending. Every anchor is checked against the real text. Raises GitOpsError when an anchor is missing or ambiguous, the file
    mixes line endings, an original line would not survive, or nothing would change. Pure.
    """
    if not isinstance(original, str) or "\x00" in original:
        raise GitOpsError("read", "the file is not text")
    newline = detect_newline(original)
    before = original.split(newline)
    lines = list(before)
    for change in changes:
        _apply_one(lines, change)
    if not _only_additions(before, lines):
        raise GitOpsError("verify", "the update would change or remove an existing line, so it was refused")
    updated = newline.join(lines)
    if updated == original:
        raise GitOpsError("verify", "the update would not change the file")
    return updated


# ----------------------------------------------------------------------------------------------------------------------- reading the base (GitHub, READ-ONLY)
def _tip(owner: str, repo: str) -> tuple[str, str]:
    """(the default branch's name, the commit it points at). Raises GitOpsError."""
    default, failure = tools._default_branch("doc_gitops", owner, repo)
    if failure is not None or not default:
        raise GitOpsError("tip", failure.message if failure is not None else "GitHub did not say which branch is the default")
    response, failure = tools._call("doc_gitops", "GET", f"/repos/{owner}/{repo}/git/ref/heads/{quote(default, safe='/')}")
    if failure is not None:
        raise GitOpsError("tip", failure.message)
    if response.status_code != 200:
        raise GitOpsError("tip", tools._api_error(response))
    try:
        return default, str(response.json()["object"]["sha"])
    except Exception:
        raise GitOpsError("tip", "GitHub's reply did not include the default branch's commit") from None


def read_raw(owner: str, repo: str, path: str, sha: str) -> str:
    """
    ``path`` exactly as it is at commit ``sha`` (the raw bytes decoded as UTF-8: nothing is redacted, because the text is going to be COMMITTED and a masked copy must never be). Raises GitOpsError.
    A GET: it cannot change anything.
    """
    if not tools.configured():
        raise GitOpsError("read", "GITHUB_PAT is not set on this server")
    headers = {**tools._headers(), "Accept": "application/vnd.github.v3.raw"}
    try:
        response = requests.request("GET", f"{tools.API}/repos/{owner}/{repo}/contents/{quote(path, safe='/')}", params={"ref": sha}, headers=headers, timeout=GITHUB_TIMEOUT_SECONDS)
    except requests.Timeout:
        raise GitOpsError("read", "GitHub did not answer in time") from None
    except requests.RequestException as exc:
        logger.error("doc_gitops: could not reach GitHub (%s)", type(exc).__name__)
        raise GitOpsError("read", "could not reach GitHub") from None
    if response.status_code != 200:
        raise GitOpsError("read", f"{path}: {tools._api_error(response)}")
    try:
        return (response.content or b"").decode("utf-8")
    except UnicodeDecodeError:
        raise GitOpsError("read", f"{path} is not UTF-8 text") from None


# ----------------------------------------------------------------------------------------------------------------------- the pull request text
def _quote(text: Any, limit: int = MAX_QUOTED_CHARS) -> str:
    """Free text as a markdown quote on ONE paragraph, cut to ``limit``. It is the executives' own words, already refused by the writers if they held a key."""
    flat = " ".join(str(text or "").split())[:limit]
    return "> " + flat if flat else "> (none given)"


def original_pr_url(number: int) -> str:
    owner, repo = tools.allowed_repo()
    return f"{GITHUB_WEB}/{owner}/{repo}/pull/{number}"


def build_pr_body(draft: dict[str, Any], files: list[str]) -> str:
    """
    The documentation PR's description: the link to the ORIGINAL merged PR, the CTO's summary, the COO's approval reasoning and a checklist. The ticked boxes are what CODE checked before it wrote;
    the one open box is for the person who reviews.
    """
    number = draft["pr_number"]
    body = (
        f"Automatic documentation update for the merged pull request {original_pr_url(number)} (#{number}"
        + (f", {draft['pr_title']}" if draft.get("pr_title") else "") + ").\n\n"
        f"Files changed: {', '.join(f'`{name}`' for name in files)}. Additions only, written under headings that already exist.\n\n"
        f"**The CTO's summary**\n{_quote(draft.get('summary'))}\n\n"
        f"**The COO's approval reasoning**\n{_quote(draft.get('decision_reasoning'))}\n\n"
        f"Draft `{draft['draft_id']}`. Written by `orchestration/doc_automator.py` after the AI_CTO drafted it and the AI_COO approved it (audit rows `cto_draft_doc_update` and `coo_approve_doc_update`).\n\n"
        "**Checks**\n"
        "- [x] Only `SYSTEM_MANUAL.md` and `docs/BACKLOG.md` are changed (the branch rule and the file list are enforced in `agents/tools.py`)\n"
        "- [x] Additions only: every original line is still there, in the same order (checked by code against the file on the default branch)\n"
        "- [x] Each file keeps the line endings it already had, so there is no whole-file rewrite\n"
        "- [x] The text was checked for key and token patterns before it was written (a pattern check, not a guarantee)\n"
        "- [ ] A person has read the diff and merges it (this pull request is never merged by the automator)\n")
    return body[:MAX_BODY_CHARS]


# ----------------------------------------------------------------------------------------------------------------------- the sequence
def run_gitops(draft: dict[str, Any]) -> dict[str, Any]:
    """
    Turn ONE approved draft into a branch, one commit per changed document and a pull request. BLOCKING (the caller runs it in a thread). Returns {"branch", "doc_pr_url", "doc_pr_number",
    "commit_hash" (the LAST commit), "files"}. Raises GitOpsError at the first failure; nothing after that step runs and nothing is retried. See the module note for the order and the rules.
    """
    number = draft["pr_number"]
    if not isinstance(number, int) or isinstance(number, bool) or number < 1:
        raise GitOpsError("branch", "the original pull request number is not valid")
    owner, repo = tools.allowed_repo()
    default, base_sha = _tip(owner, repo)
    ready: list[tuple[str, str]] = []
    for name in ALLOWED_FILES:  # a fixed order, and ONLY the two documents, whatever the draft says
        mine = [c for c in draft.get("changes", []) if c.get("file") == name]
        if mine:
            ready.append((name, apply_changes(read_raw(owner, repo, name, base_sha), mine)))
    if not ready or any(c.get("file") not in ALLOWED_FILES for c in draft.get("changes", [])):
        raise GitOpsError("verify", "the draft names no document, or a file outside the two allowed documents")
    branch = f"{tools.DOC_SYNC_PREFIX}{number}"
    created = tools.github_create_branch(owner, repo, branch, doc_sync=True)
    if not created.ok:
        raise GitOpsError("branch", created.message)
    if created.data.get("sha") != base_sha:  # the default branch moved between the read and the branch: the files above are stale. The new branch is left for a person to delete.
        raise GitOpsError("stale_base", f"{default} changed while the update was being prepared, so nothing was committed (branch {branch} was created and is empty)")
    commit_hash = ""
    for name, text in ready:
        written = tools.github_write_file(owner, repo, branch, name, text, COMMIT_MESSAGE.format(n=number), doc_sync=True, max_bytes=tools.DOC_SYNC_MAX_FILE_BYTES)
        if not written.ok:
            raise GitOpsError("write", f"{name}: {written.message}")
        commit_hash = str(written.data.get("commit_sha") or "")
    opened = tools.github_open_pr(owner, repo, branch, PR_TITLE.format(n=number), build_pr_body(draft, [name for name, _ in ready]), doc_sync=True)
    if not opened.ok:
        raise GitOpsError("pull_request", opened.message)
    return {"branch": branch, "doc_pr_url": str(opened.data.get("pr_url") or ""), "doc_pr_number": opened.data.get("pr_number"), "commit_hash": commit_hash, "files": [name for name, _ in ready]}

