"""
LIVE TEST of the whole Emergency Response flow (Steps 1 to 3), against the LOCAL governance database (the boot-guard refuses a remote one):

    emergency_fetch -> propose_hotfix -> run_sandbox_tests -> create_emergency_pr (refused: not approved) -> coo_approve_hotfix (the CTO is refused, the COO approves)
    -> create_emergency_pr -> [a person merges the PR] -> rollback_hotfix -> the full audit trail.

    cd backend; python scripts/try_emergency_flow.py

THE MODEL IS NOT INVOLVED: the tools are called directly, as the Step 1 and 2 live tests did.

GIT IS REAL BUT NOT YOUR REPOSITORY. The checkout is cloned into a temp directory whose ``origin`` is a local BARE repository, and hotfix_io is pointed at the clone. So the branch, the commit, the push, the
merge a person would make and the revert are all real git, but nothing touches the real repository's branches or its GitHub remote. The GitHub API is NOT mocked: with no GITHUB_PAT the tool must fail
gracefully (the local commit is kept, the error is on the audit record), and that is what this prints. COO_AUTO_APPROVAL is switched on for THIS process only.
"""

import asyncio
import json
import os
import shutil
import subprocess
import sys
import tempfile
from pathlib import Path

BACKEND_DIR = Path(__file__).resolve().parent.parent
if str(BACKEND_DIR) not in sys.path:
    sys.path.insert(0, str(BACKEND_DIR))

from dotenv import load_dotenv  # noqa: E402

load_dotenv(BACKEND_DIR / ".env")
os.environ["COO_AUTO_APPROVAL"] = "on"  # this process only: the COO's switch is off as shipped

import try_hotfix_flow as step2  # noqa: E402  (the Step 2 live script: its hypothetical patch)
from app.agents import coo_emergency_tools as coo  # noqa: E402
from app.agents import cto_emergency_tools as et  # noqa: E402
from app.agents import hotfix_io as hio  # noqa: E402
from app.governance import db  # noqa: E402

REAL_REPO = BACKEND_DIR.parent
ACTIONS = ("cto_emergency_fetch", "cto_propose_hotfix", "cto_run_sandbox_tests", "coo_approve_hotfix", "coo_reject_hotfix", "cto_create_emergency_pr", "cto_rollback_hotfix", "cto_rollback_hotfix_confirmed")


def sh(args, cwd) -> str:
    done = subprocess.run(["git", *args], cwd=str(cwd), capture_output=True, text=True, encoding="utf-8", check=False)
    return (done.stdout + done.stderr).strip()


def show(title: str, value) -> None:
    print(f"\n=== {title}")
    print(value if isinstance(value, str) else json.dumps(value, indent=2, default=str))


def brief(result: dict, *keys: str) -> dict:
    return {k: result.get(k) for k in keys if k in result}


def scratch_clone(tmp: Path) -> Path:
    """A clone of the real checkout (committed HEAD) whose origin is a local bare repository holding main."""
    bare, clone = tmp / "origin.git", tmp / "repo"
    sh(["init", "--bare", "-b", "main", str(bare)], tmp)
    sh(["clone", "--local", "--quiet", str(REAL_REPO), str(clone)], tmp)
    for key in ("user.name", "user.email"):
        sh(["config", key, sh(["config", key], REAL_REPO) or "emergency-test"], clone)
    sh(["checkout", "-B", "main"], clone)
    sh(["remote", "set-url", "origin", str(bare)], clone)
    sh(["push", "--quiet", "origin", "main"], clone)
    return clone


async def audit_trail(first_id: int) -> list[dict]:
    def read(conn_first):
        with db.transaction() as conn:
            cur = conn.cursor()
            cur.execute('SELECT "id","actorId","action","targetType","targetId","details" FROM "AdminAuditLog" WHERE "id" >= %s AND "action" = ANY(%s) ORDER BY "id"', [conn_first, list(ACTIONS)])
            return db.fetch_all(cur)

    return await db.run(read, first_id)


def trail_line(row: dict) -> str:
    d = row["details"] if isinstance(row["details"], dict) else json.loads(row["details"])
    keep = ("outcome", "status", "error", "reason", "total", "passed", "failed", "verdict", "comments", "branch", "commit_hash", "pushed", "pr_url", "pr_error", "push_error", "revert_commit_hash", "caller", "stage")
    facts = {k: (str(d[k])[:90] if k in ("reason", "pr_error", "push_error", "verdict") else d[k]) for k in keep if k in d and d[k] not in (None, "")}
    return f"#{row['id']:<6} {row['actorId']:<7} {row['action']:<31} {json.dumps(facts, default=str)}"


async def main() -> int:
    print("local governance database configured:", db.is_configured())
    if not db.is_configured():
        print("No local database: set GOVERNANCE_DATABASE_URL in backend/.env (the prisma dev server).")
        return 2
    real_head, real_branch = sh(["rev-parse", "HEAD"], REAL_REPO), sh(["rev-parse", "--abbrev-ref", "HEAD"], REAL_REPO)
    tmp = Path(tempfile.mkdtemp(prefix="emergency_live_"))
    try:
        clone = scratch_clone(tmp)
        hio.repo_dir = lambda: clone  # the sources, the sandbox copy and git all use the scratch clone; emergency_fixes stays the real (git-ignored) folder
        fetched = await et.emergency_fetch("agent_audit", 24, {}, 5)
        show("1. emergency_fetch (the incident)", brief(fetched, "ok", "data_type", "returned", "total_matching", "audit_id"))
        if not fetched.get("ok"):
            return 1
        incident, first_id = str(fetched["audit_id"]), int(fetched["audit_id"])
        proposed = await et.propose_hotfix(incident, "Reword a comment in cto_agent.py so it reads naturally (hypothetical fix for the live test).", [step2.TARGET], step2.build_patch(),
                                           root_cause="Hypothetical: the comment on the emergency_fetch counter reads awkwardly. No real fault; this exercises the pipeline.")
        show("2. propose_hotfix", brief(proposed, "ok", "incident_id", "status", "patch_path", "report_path", "audit_id"))
        tested = await et.run_sandbox_tests(incident, "affected")
        show("3. run_sandbox_tests (affected)", brief(tested, "ok", "total", "passed", "failed", "errors", "skipped", "verdict", "seconds"))
        early = await et.create_emergency_pr(incident)
        show("4. create_emergency_pr BEFORE approval (must be refused)", brief(early, "ok", "status", "message"))
        cto_try = await coo.coo_approve_hotfix(incident, True, "the CTO approving its own fix", caller="cto")
        show("5. the CTO tries to approve its own hotfix (must be refused)", brief(cto_try, "ok", "status", "error", "message"))
        approved = await coo.coo_approve_hotfix(incident, True, "Reviewed the report and the sandbox run: a one-line comment change, tests pass. Approved.")
        show("6. coo_approve_hotfix (the COO)", brief(approved, "ok", "incident_id", "status", "comments", "audit_id", "message"))
        shipped = await et.create_emergency_pr(incident)
        show("7. create_emergency_pr (real git in the scratch clone; the GitHub API is real, so no token means no PR)", brief(shipped, "ok", "status", "branch", "commit_hash", "pushed", "pr_url", "push_error", "pr_error", "message"))
        branch = shipped.get("branch")
        if branch:
            print(f"\n   branch in the clone: {sh(['branch', '--list', 'emergency/*'], clone)}")
            print(f"   commit subject: {sh(['log', '-1', '--format=%s', branch], clone)}")
            print(f"   files changed: {sh(['show', '--stat', '--format=', branch], clone)}")
            print(f"   branch on the (local bare) remote: {sh(['ls-remote', '--heads', 'origin'], clone)}")
            sh(["merge", "--no-ff", "-m", "merge the emergency PR (a person did this)", branch], clone)
            sh(["push", "--quiet", "origin", "main"], clone)
            show("8. a person merges the pull request into main (done by hand here: no tool can)", f"main is now {sh(['rev-parse', '--short', 'HEAD'], clone)}")
            rolled = await et.rollback_hotfix(incident)
            show("9. rollback_hotfix (the fix is deployed, so it can be reverted)", brief(rolled, "ok", "status", "branch", "revert_commit_hash", "pushed", "audit_id", "confirmation_audit_id", "message"))
        trail = await audit_trail(first_id)
        show(f"10. THE FULL AUDIT TRAIL (AdminAuditLog, id >= {first_id}, the emergency actions)", "\n".join(trail_line(r) for r in trail))
        show("11. files in backend/emergency_fixes/ for this incident", "\n".join(sorted(p.name for p in hio.fixes_dir().glob(f"{incident}_*"))))
        after_head, after_branch = sh(["rev-parse", "HEAD"], REAL_REPO), sh(["rev-parse", "--abbrev-ref", "HEAD"], REAL_REPO)
        print("\nREAL repository untouched: same HEAD and branch ->", (after_head, after_branch) == (real_head, real_branch), "| emergency branches in it:", repr(sh(["branch", "--list", "emergency/*"], REAL_REPO)))
        return 0 if shipped.get("branch") else 1
    finally:
        def force(function, path, _):
            os.chmod(path, 0o700)
            function(path)

        shutil.rmtree(tmp, onerror=force)


if __name__ == "__main__":
    sys.exit(asyncio.run(main()))
