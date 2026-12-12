"""
LIVE spot-check of the CONSCIOUS LAYER against the REAL models (a few cents per run; needs ANTHROPIC_API_KEY). A dry run is the DEFAULT.

    backend\\venv\\Scripts\\python.exe backend\\scripts\\try_conscious_layer.py          (prints what it would do; calls nothing)
    backend\\venv\\Scripts\\python.exe backend\\scripts\\try_conscious_layer.py --run    (three messages, one user, in order: neutral, frustrated, positive)

For each message: the REAL Chief of Staff entry point (orchestrate_request, plan only) runs with ENABLE_CONSCIOUS_LAYER on, so the REAL Haiku classifies the sentiment while the REAL router and
decomposer run; the plan's ``conscious`` section is the sentiment and the tone profile. Then the REAL CAO answers with that plan (use_rag=False, no tools, no audit row, so no Pinecone and nothing
else is touched). For the two messages whose tone changes, the CAO also answers the same message WITHOUT the tone, so the effect of the instructions can be seen side by side.
After each message the emotional memory of the demo user is read back from the database and printed.

DATABASE. Rows are written only to a LOCAL database (the run REFUSES to start otherwise). The demo user's rows are deleted at the start, so a run is repeatable. Nothing here writes to Neon.
It also times a plan-only call with the layer OFF and ON, to show that the layer runs beside routing and does not add its own call time.
"""

from __future__ import annotations

import argparse
import json
import os
import re
import sys
import time
from datetime import datetime, timezone
from pathlib import Path

BACKEND_DIR = Path(__file__).resolve().parent.parent
if str(BACKEND_DIR) not in sys.path:
    sys.path.insert(0, str(BACKEND_DIR))

from dotenv import load_dotenv  # noqa: E402

load_dotenv(BACKEND_DIR / ".env")

USER = "live-conscious-demo"
QUERIES = (
    ("neutral", "What's the ideal pH for tilapia?"),
    ("frustrated", "I've asked this three times and nobody's helping! My ammonia is killing fish!"),
    ("positive", "Thanks! That worked perfectly, the fish are doing great now!"),
)
LOG_DIR = BACKEND_DIR / "logs" / "conscious_live_runs"


def database_is_safe() -> tuple[bool, str]:
    from app.governance import db

    if not db.is_configured():
        return False, "none configured (the memory and audit rows need a LOCAL database)"
    try:
        args = db.parse_url(db.database_url())
    except Exception:
        return False, "unreadable"
    return args["host"] in db.LOCAL_HOSTS, db.describe_target(args)


def words(text: str) -> int:
    return len(re.findall(r"\S+", text or ""))


def clean_demo_rows() -> None:
    import hashlib

    from app.governance import conscious_audit, db
    from app.governance import emotional_memory_store as store

    with db.transaction() as conn:
        cur = conn.cursor()
        cur.execute('DELETE FROM "ExecutiveMemory" WHERE "vectorId" = %s AND "role" = %s', (store.memory_key(USER), store.ROLE))
        cur.execute('DELETE FROM "AdminAuditLog" WHERE "actorId" = %s AND "details"->>%s = %s', (conscious_audit.AUDIT_ACTOR, "user_hash", hashlib.sha256(USER.encode("utf-8")).hexdigest()[:12]))


def audit_rows() -> list[dict]:
    import hashlib

    from app.governance import conscious_audit, db

    with db.transaction() as conn:
        cur = conn.cursor()
        cur.execute('SELECT "id","action","details" FROM "AdminAuditLog" WHERE "actorId" = %s AND "details"->>%s = %s ORDER BY "id"',
                    (conscious_audit.AUDIT_ACTOR, "user_hash", hashlib.sha256(USER.encode("utf-8")).hexdigest()[:12]))
        return db.fetch_all(cur)


def cao_answer(message: str, plan: dict | None) -> tuple[str, float]:
    import asyncio

    from app.agents import cao_agent

    started = time.monotonic()
    result = asyncio.run(cao_agent.get_cao_result(message, None, use_rag=False, audit=False, memory=False, tools=False, user_id=USER, **({"execution_plan": plan} if plan else {})))  # the CAO's own model: no tier is asked for
    return result.reply, time.monotonic() - started


def run_one(label: str, message: str, out: dict) -> None:
    from app.governance import emotional_memory_store as store
    from app.orchestration import chief_of_staff as cos
    from app.orchestration import conscious_layer

    print(f"\n{'=' * 100}\n{label.upper()}: {message}\n{'=' * 100}")
    started = time.monotonic()
    plan = cos.orchestrate_request(message, "consultation", [], USER, False)  # plan only: the endpoint's own call
    routing_seconds = time.monotonic() - started
    conscious = plan.get("conscious") or {}
    print(f"[plan-only call: {routing_seconds:.1f}s]  query_type={plan.get('query_type')}")
    print(f"SENTIMENT: {conscious.get('sentiment')}  confidence={conscious.get('confidence')}  status={conscious.get('status')}")
    print(f"  reasoning: {conscious.get('reasoning')}")
    tone = conscious.get("tone") or {}
    print(f"TONE PROFILE: format={tone.get('format_preference')}  max_words={tone.get('max_word_count')}  memory_used={conscious.get('memory_used')}")
    print(f"  instructions: {tone.get('tone_instructions') or '(none: a neutral message is not adapted)'}")
    print(f"FEEDBACK SIGNAL: {conscious.get('feedback_signal')}")
    reply, seconds = cao_answer(message, plan)
    print(f"\nCAO ANSWER WITH THE TONE APPLIED ({words(reply)} words, {seconds:.1f}s):\n{reply}")
    entry = {"label": label, "message": message, "conscious": conscious, "answer_words": words(reply), "answer": reply, "plan_seconds": round(routing_seconds, 2)}
    if tone.get("tone_instructions"):
        plain, plain_seconds = cao_answer(message, None)
        print(f"\nSAME QUESTION, NO TONE ({words(plain)} words, {plain_seconds:.1f}s):\n{plain}")
        print(f"\n>>> WORDS: {words(plain)} without the tone -> {words(reply)} with it")
        entry.update(untoned_words=words(plain), untoned_answer=plain)
    conscious_layer.wait_for_persistence(60)
    memory = store.get_emotional_memory(USER)
    print(f"\nEMOTIONAL MEMORY AFTER THIS MESSAGE:\n{json.dumps(memory.as_dict(), indent=2)}")
    entry["memory_after"] = memory.as_dict()
    out["messages"].append(entry)


def timing(out: dict) -> None:
    from app.orchestration import chief_of_staff as cos

    print(f"\n{'=' * 100}\nLATENCY: the same plan-only call with the layer OFF and ON (three each, alternating)\n{'=' * 100}")
    probe = "Assess the biological risk of an ammonia spike in our tilapia nursery and what it will cost us to respond."
    times = {"off": [], "on": []}
    for _ in range(3):
        for mode in ("off", "on"):
            os.environ["ENABLE_CONSCIOUS_LAYER"] = "true" if mode == "on" else "false"
            began = time.monotonic()
            cos.orchestrate_request(probe, "consultation", [], USER, False)
            times[mode].append(round(time.monotonic() - began, 2))
    os.environ["ENABLE_CONSCIOUS_LAYER"] = "true"
    print(f"OFF: {times['off']} s   ON: {times['on']} s   (mean off {sum(times['off']) / 3:.2f}s, on {sum(times['on']) / 3:.2f}s)")
    out["latency"] = times


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--run", action="store_true", help="Really call the models and write rows to the LOCAL database.")
    args = parser.parse_args(argv)
    safe, target = database_is_safe()
    print(f"database: {target}")
    if not args.run:
        print("\nDRY RUN: nothing was called. Add --run to do it.")
        return 0
    if not safe:
        print("REFUSED: this run writes rows and only runs against a LOCAL database.")
        return 2
    if not os.getenv("ANTHROPIC_API_KEY"):
        print("REFUSED: ANTHROPIC_API_KEY is not set.")
        return 2
    os.environ["ENABLE_CONSCIOUS_LAYER"] = "true"
    clean_demo_rows()
    out: dict = {"ran_at": datetime.now(timezone.utc).isoformat(timespec="seconds"), "user": USER, "messages": []}
    for label, message in QUERIES:
        run_one(label, message, out)
    rows = audit_rows()
    print(f"\n{'=' * 100}\nAUDIT ROWS WRITTEN FOR THE DEMO USER ({len(rows)}): length and hash only\n{'=' * 100}")
    for row in rows:
        print(f"  #{row['id']} {row['action']}: {json.dumps(row['details'] if isinstance(row['details'], dict) else json.loads(row['details']))}")
    out["audit_rows"] = [{"id": r["id"], "action": r["action"]} for r in rows]
    timing(out)
    LOG_DIR.mkdir(parents=True, exist_ok=True)
    path = LOG_DIR / f"run_{datetime.now().strftime('%Y%m%d_%H%M%S')}.json"
    path.write_text(json.dumps(out, indent=2, default=str), encoding="utf-8")
    print(f"\nfull record: {path}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
