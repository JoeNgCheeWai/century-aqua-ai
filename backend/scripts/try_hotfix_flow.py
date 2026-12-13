"""
LIVE TEST of the CTO's Step 2 tools, against the LOCAL governance database (the boot-guard refuses a remote one): an incident is opened with emergency_fetch, a hotfix is proposed for it, and the proposal is
tested in the sandbox. The model is NOT involved (the tools are called directly, as Step 1's live test did).

    cd backend; python scripts/try_hotfix_flow.py

THE HOTFIX IS HYPOTHETICAL. cto_agent.py has no real typo, so the "fix" is a one-word wording change in a COMMENT, built from the file's real current text so the patch matches. Nothing is applied to the real
code (the tools cannot): the proposal lands in backend/emergency_fixes/ (git-ignored) and the sandbox copy is deleted after the run. Rows written to the local AdminAuditLog: cto_emergency_fetch,
cto_propose_hotfix, cto_run_sandbox_tests (plus refusals if the script is told to try them with --refusals).
"""

import asyncio
import json
import sys
from pathlib import Path

BACKEND_DIR = Path(__file__).resolve().parent.parent
if str(BACKEND_DIR) not in sys.path:
    sys.path.insert(0, str(BACKEND_DIR))

from dotenv import load_dotenv  # noqa: E402

load_dotenv(BACKEND_DIR / ".env")

from app.agents import cto_emergency_tools as et  # noqa: E402
from app.agents import hotfix_io as hio  # noqa: E402
from app.governance import db  # noqa: E402

TARGET = "backend/app/agents/cto_agent.py"
ANCHOR = "emergency_fetches = 0  # emergency_fetch calls in THIS answer"
REWORDED = "emergency_fetches = 0  # emergency_fetch calls made in THIS answer"


def build_patch() -> str:
    """A unified diff that rewords one comment, built from the real file so every context line matches (line numbers are deliberately left approximate: the tool places hunks by context)."""
    lines = (hio.repo_dir() / TARGET).read_bytes().decode("utf-8").replace("\r\n", "\n").split("\n")
    at = next(i for i, line in enumerate(lines) if ANCHOR in line)
    before, after = lines[at - 3:at], lines[at + 1:at + 4]
    body = [" " + line for line in before] + ["-" + lines[at], "+" + lines[at].replace(ANCHOR, REWORDED)] + [" " + line for line in after]
    return f"--- a/{TARGET}\n+++ b/{TARGET}\n@@ -1,7 +1,7 @@\n" + "\n".join(body) + "\n"


def show(title: str, value) -> None:
    print(f"\n=== {title}")
    print(value if isinstance(value, str) else json.dumps(value, indent=2, default=str))


async def main() -> int:
    print("local governance database configured:", db.is_configured())
    if not db.is_configured():
        print("No local database: set GOVERNANCE_DATABASE_URL in backend/.env (the prisma dev server).")
        return 2
    fetched = await et.emergency_fetch("agent_audit", 24, {}, 5)
    show("1. emergency_fetch (the incident)", {k: fetched.get(k) for k in ("ok", "data_type", "returned", "total_matching", "audit_id", "summary")})
    if not fetched.get("ok"):
        return 1
    incident = str(fetched["audit_id"])
    patch = build_patch()
    show("2. the hypothetical patch (a comment reworded)", patch)
    proposed = await et.propose_hotfix(incident, "Reword a comment in cto_agent.py so it reads naturally (hypothetical fix for the live test).", [TARGET], patch,
                                       root_cause="Hypothetical: the comment on the emergency_fetch counter reads awkwardly. No real fault; this exercises the pipeline.")
    show("3. propose_hotfix", proposed)
    if not proposed.get("ok"):
        return 1
    for name in (f"{incident}_patch.diff", f"{incident}_report.md"):
        path = hio.fixes_dir() / name
        print(f"   file exists: backend/emergency_fixes/{name} -> {path.is_file()} ({path.stat().st_size if path.is_file() else 0} bytes)")
    tested = await et.run_sandbox_tests(incident, "affected")
    show("4. run_sandbox_tests (affected)", {k: v for k, v in tested.items() if k != "output_summary"})
    show("5. output_summary (what the CTO sees, at most 2000 characters)", tested.get("output_summary", ""))
    show("6. incident report (backend/emergency_fixes/%s_report.md)" % incident, (hio.fixes_dir() / f"{incident}_report.md").read_text(encoding="utf-8"))
    real = (hio.repo_dir() / TARGET).read_bytes().decode("utf-8")
    print("\nreal cto_agent.py still has the ORIGINAL comment (nothing was applied):", ANCHOR in real and REWORDED not in real)
    return 0 if tested.get("ok") else 1


if __name__ == "__main__":
    sys.exit(asyncio.run(main()))
