"""
THE GIT HALF of the emergency workflow (Step 3): the only code in the emergency tools that runs git or talks to GitHub. cto_emergency_tools.create_emergency_pr / rollback_hotfix call it; it never decides
whether they MAY (that is the COO's approval, checked by the tools before they get here).

WHAT IT DOES. ``commit_patch`` makes the branch ``emergency/fix-<id>``, applies the stored patch and commits it. ``push_branch`` pushes that ONE branch. ``open_pr`` opens a pull request through the
GitHub API (the same token and repository rules as app/agents/tools.py). ``revert_commit`` reverts the hotfix commit. All of it runs in a THROW-AWAY WORKTREE in the system temp directory, so the user's
working tree, current branch and uncommitted files are never touched, and it is deleted afterwards. Only the new branch stays in the repository.

WHAT IT CAN NEVER DO. No force push, no push of any branch but ``emergency/fix-<id>`` or ``emergency/rollback-<id>`` (an explicit refspec), no merge, no write to the default branch, no deploy. A PR
is a proposal: a person reviews and merges it. Branch names are built from a validated incident number only; every git call is an argument LIST (no shell), with a timeout and no prompt.

Raises only GitError (a plain, redacted reason), which the tools turn into an audited refusal. A failed push or PR leaves the local commit in place (the CTO or a person can retry).
"""

from __future__ import annotations

import contextlib
import os
import re
import shutil
import subprocess
import tempfile
from dataclasses import dataclass
from pathlib import Path
from typing import Iterator

from app.agents import hotfix_io as hio
from app.agents import hotfix_support as hs

GIT_TIMEOUT_SECONDS, PUSH_TIMEOUT_SECONDS = 60, 90
FIX_PREFIX, ROLLBACK_PREFIX, REMOTE = "emergency/fix-", "emergency/rollback-", "origin"
MAX_SUBJECT_CHARS = 150
_HASH = re.compile(r"^[0-9a-f]{40}$")


class GitError(Exception):
    """A git or GitHub step that could not be done. The message is plain text, redacted, and holds no secret."""


@dataclass
class GitResult:
    ok: bool
    code: int | None
    out: str
    err: str


def fix_branch(incident: str) -> str:
    return f"{FIX_PREFIX}{int(incident)}"


def rollback_branch(incident: str) -> str:
    return f"{ROLLBACK_PREFIX}{int(incident)}"


def _env() -> dict[str, str]:
    env = dict(os.environ)  # git needs HOME, PATH and the user's credential helper; the GitHub token is never put on a command line
    env.update({"GIT_TERMINAL_PROMPT": "0", "GCM_INTERACTIVE": "never", "LC_ALL": "C", "GIT_OPTIONAL_LOCKS": "0"})
    return env


def _clip(raw: bytes) -> str:
    return hs.redact(raw.decode("utf-8", "replace").replace("\r\n", "\n").strip())[:600]


def git(args: list[str], cwd: Path, timeout: float = GIT_TIMEOUT_SECONDS) -> GitResult:
    """One git command (an argument list, no shell). Never raises: a missing git, a timeout and a failure are all a GitResult with ok False."""
    try:
        done = subprocess.run(["git", *args], cwd=str(cwd), env=_env(), stdin=subprocess.DEVNULL, capture_output=True, timeout=timeout, check=False,
                              creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
    except subprocess.TimeoutExpired:
        return GitResult(False, None, "", f"git {args[0]} timed out after {int(timeout)} seconds")
    except OSError:
        return GitResult(False, None, "", "git is not available on this server")
    return GitResult(done.returncode == 0, done.returncode, _clip(done.stdout), _clip(done.stderr))


def _must(result: GitResult, what: str) -> GitResult:
    if not result.ok:
        raise GitError(f"{what} failed: {(result.err or result.out or 'no detail')[:300]}")
    return result


def root() -> Path:
    return hio.repo_dir()


def head_commit(cwd: Path | None = None) -> str:
    out = _must(git(["rev-parse", "HEAD"], cwd or root()), "reading HEAD").out.strip()
    if not _HASH.match(out):
        raise GitError("reading HEAD failed: unexpected output")
    return out


def commit_exists(commit: str) -> bool:
    """True when ``commit`` (a full hash) is a commit in this repository."""
    return bool(_HASH.match(str(commit))) and git(["cat-file", "-e", f"{commit}^{{commit}}"], root()).ok


def branch_exists(branch: str) -> bool:
    return git(["show-ref", "--verify", "--quiet", f"refs/heads/{branch}"], root()).ok


def remote_url() -> str | None:
    """The URL of the ``origin`` remote with any password removed, or None when no remote is configured."""
    result = git(["remote", "get-url", REMOTE], root())
    return re.sub(r"//[^/@\s]+@", "//", result.out.strip()) if result.ok and result.out.strip() else None


@contextlib.contextmanager
def worktree(branch: str, base: str) -> Iterator[Path]:
    """A throw-away worktree on a NEW ``branch`` made from ``base``. Always removed afterwards; the branch stays in the repository."""
    folder = Path(tempfile.mkdtemp(prefix="emergency_wt_"))
    added = False
    try:
        _must(git(["worktree", "add", "-b", branch, str(folder), base], root()), "creating the worktree")
        added = True
        yield folder
    finally:
        if added:
            git(["worktree", "remove", "--force", str(folder)], root())
        shutil.rmtree(folder, ignore_errors=True)
        git(["worktree", "prune"], root())


def subject_for(incident: str, description: str) -> str:
    """The commit subject: ``[EMERGENCY] Incident #<id>: <description>`` on one line, redacted, at most MAX_SUBJECT_CHARS."""
    text = " ".join(hs.redact(description or "").split()) or "hotfix"
    return f"[EMERGENCY] Incident #{int(incident)}: {text}"[:MAX_SUBJECT_CHARS].rstrip()


def commit_patch(incident: str, patch_file: Path, subject: str, body: str = "") -> dict[str, str]:
    """
    Branch ``emergency/fix-<id>`` from the current HEAD, apply ``patch_file`` (in the worktree, never the real working tree) and commit. Returns {branch, commit_hash, base_commit}. Raises GitError.
    The patch paths are checked against the hotfix path rules AGAIN (the file could have been edited since approval), and a patch that no longer fits is refused. If the commit fails the new
    branch is deleted again, so a failed attempt leaves nothing behind and can be retried.
    """
    branch = fix_branch(incident)
    if branch_exists(branch):
        raise GitError(f"the branch {branch} already exists: a commit for this incident was already made")
    try:
        touched = list(hs.parse_patch(patch_file.read_bytes().decode("utf-8")))
    except (OSError, UnicodeDecodeError, hs.HotfixError) as exc:
        raise GitError(f"the stored patch is not usable: {hs.redact(str(exc))[:200]}") from None
    base = head_commit()
    try:
        with worktree(branch, base) as work:
            flags = ["--whitespace=nowarn"]
            if not git(["apply", "--check", *flags, str(patch_file)], work).ok:
                flags.append("--ignore-whitespace")  # a Windows checkout and the patch may differ in line endings
            _must(git(["apply", *flags, str(patch_file)], work), "applying the patch (it no longer fits the current code)")
            _must(git(["add", "--", *touched], work), "staging the patch")
            _must(git(["commit", "--no-gpg-sign", "-m", subject + ("\n\n" + body.strip() if body.strip() else "")], work), "committing")
            commit = head_commit(work)
    except GitError:
        git(["branch", "-D", branch], root())  # nothing was committed: do not leave an empty branch that would block the retry
        raise
    return {"branch": branch, "commit_hash": commit, "base_commit": base}


def push_branch(branch: str) -> GitResult:
    """Push ONE emergency branch to origin (an explicit refspec, never forced, never any other branch). A refused or failed push is a result, not an exception."""
    if not re.fullmatch(r"emergency/(fix|rollback)-\d{1,10}", branch):
        return GitResult(False, None, "", "refusing to push a branch that is not an emergency branch")
    if remote_url() is None:
        return GitResult(False, None, "", "no git remote named origin is configured")
    return git(["push", REMOTE, f"refs/heads/{branch}:refs/heads/{branch}"], root(), PUSH_TIMEOUT_SECONDS)


def default_ref() -> str | None:
    """The default branch as a ref this repository has: ``origin/main`` when it exists, else ``main``, else None."""
    for ref in (f"{REMOTE}/main", "main"):
        if git(["rev-parse", "--verify", "--quiet", ref], root()).ok:
            return ref
    return None


def is_deployed(commit: str) -> bool:
    """True when ``commit`` is in the history of the default branch: a hotfix is DEPLOYED only once it is merged there (a commit on an emergency branch deploys nothing)."""
    ref = default_ref()
    return bool(ref) and bool(_HASH.match(str(commit))) and git(["merge-base", "--is-ancestor", commit, ref], root()).ok


def revert_commit(incident: str, commit: str, subject: str) -> dict[str, str]:
    """
    ``git revert`` of the hotfix ``commit`` on a new branch ``emergency/rollback-<id>`` made from the default branch (a worktree again). Returns {branch, revert_commit_hash}. Raises GitError, and
    deletes the new branch if the revert fails (a conflict), so it can be retried or done by hand.
    """
    branch, ref = rollback_branch(incident), default_ref()
    if ref is None:
        raise GitError("no default branch (main) was found to revert on")
    if branch_exists(branch):
        raise GitError(f"the branch {branch} already exists: a rollback for this incident was already made")
    try:
        with worktree(branch, ref) as work:
            _must(git(["revert", "--no-edit", "--no-gpg-sign", commit], work), "reverting the commit (it may conflict with later changes)")
            _must(git(["commit", "--amend", "--no-gpg-sign", "-m", subject], work), "naming the revert commit")
            revert = head_commit(work)
    except GitError:
        git(["branch", "-D", branch], root())
        raise
    return {"branch": branch, "revert_commit_hash": revert}


def open_pr(branch: str, title: str, body: str) -> dict[str, str | int]:
    """
    Open a pull request from ``branch`` into the default branch with the GitHub API (the token and the allowed repository come from app/agents/tools.py). Returns {pr_url, pr_number}. Raises
    GitError saying why not (no token, origin is another repository, GitHub refused). Never merges.
    """
    from app.agents import execution_plan as plan_rules
    from app.agents import tools

    if not tools.configured():
        raise GitError("GITHUB_PAT is not set on this server, so no pull request was opened")
    owner, repo = tools.allowed_repo()
    if f"{owner}/{repo}".lower() not in (remote_url() or "").lower():
        raise GitError("the origin remote is not the project's repository, so no pull request was opened")
    default, failure = tools._default_branch("emergency_pr", owner, repo)
    if failure:
        raise GitError(failure.message)
    payload = {"title": " ".join(title.split())[:200], "head": branch, "base": default, "body": hs.redact(body)[: plan_rules.MAX_BODY_CHARS + 500]}
    response, failure = tools._call("emergency_pr", "POST", f"/repos/{owner}/{repo}/pulls", json=payload)
    if failure:
        raise GitError(failure.message)
    if response.status_code != 201:
        raise GitError(tools._api_error(response))
    try:
        data = response.json()
        return {"pr_url": str(data["html_url"]), "pr_number": int(data["number"])}
    except Exception:  # noqa: BLE001
        raise GitError("GitHub opened the pull request but its reply was unreadable; check the repository") from None
