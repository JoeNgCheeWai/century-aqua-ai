"""
The kill switch (Clause 15): atomic reset of an executive agent.

What a reset does, in ONE database transaction (all or nothing):
  1. clears the agent's stored conversation buffer (AgentState.conversationHistory),
  2. bumps AgentState.resetEpoch, which cancels any history a caller is holding
     (callers send the epoch they saw; a stale epoch means "ignore my history"),
  3. sets lastReset and zeroes the violation counter,
  4. writes an AdminAuditLog line: who reset it and when.
"Resets to the base constitution" needs no stored change: the constitution is code,
prepended to every call (base_constitution.build_system_prompt), so a reset agent
starts its next answer from exactly the constitution and its own role prompt.

What a reset does NOT do: it never deletes AgentAuditLog (accountability must
survive a reset), and it cannot reach into a caller's browser. Callers must honour
the epoch (the CAO endpoint does).
"""

from __future__ import annotations

import logging
from datetime import datetime, timezone
from typing import Any

from app.agents import registry
from app.governance import db

logger = logging.getLogger(__name__)


class UnknownAgentError(Exception):
    pass


def _reset_sync(agent_id: str, admin_id: str, ip: str | None, now: datetime) -> dict[str, Any]:
    with db.transaction() as conn:
        cur = conn.cursor()
        # Lock the row (creating it if this agent has never been used) so two resets cannot interleave.
        cur.execute(
            'INSERT INTO "AgentState" ("agentId","conversationHistory","resetEpoch","constitutionalViolations","updatedAt") '
            "VALUES (%s,CAST('[]' AS jsonb),0,0,%s) ON CONFLICT (\"agentId\") DO NOTHING",
            (agent_id, db.naive_utc(now)),
        )
        cur.execute(
            'SELECT jsonb_array_length("conversationHistory"), "constitutionalViolations", "resetEpoch" FROM "AgentState" WHERE "agentId" = %s FOR UPDATE',
            (agent_id,),
        )
        cleared, violations_before, epoch_before = cur.fetchone()
        cur.execute(
            'UPDATE "AgentState" SET "conversationHistory" = CAST(\'[]\' AS jsonb), "resetEpoch" = "resetEpoch" + 1, '
            '"lastReset" = %s, "constitutionalViolations" = 0, "updatedAt" = %s WHERE "agentId" = %s RETURNING "resetEpoch"',
            (db.naive_utc(now), db.naive_utc(now), agent_id),
        )
        new_epoch = cur.fetchone()[0]
        cur.execute(
            'INSERT INTO "AdminAuditLog" ("actorId","action","targetType","targetId","details","ipAddress","timestamp") '
            "VALUES (%s,'agent_reset','Agent',%s,CAST(%s AS jsonb),%s,%s)",
            (
                admin_id,
                agent_id,
                db.json_param(
                    {
                        "clearedEntries": cleared,
                        "violationsBefore": violations_before,
                        "epochBefore": epoch_before,
                        "epochAfter": new_epoch,
                    }
                ),
                ip,
                db.naive_utc(now),
            ),
        )
        return {
            "agentId": agent_id,
            "clearedEntries": int(cleared),
            "resetEpoch": int(new_epoch),
            "lastReset": now.isoformat(),
        }


async def reset_agent(agent_id: str, admin_id: str, ip: str | None = None, now: datetime | None = None) -> dict[str, Any]:
    """
    Reset one agent. Raises UnknownAgentError for an unregistered agent and
    db.GovernanceDBError if the database is unavailable; in both cases nothing was changed.
    """
    if not registry.is_known(agent_id):
        raise UnknownAgentError(agent_id)
    if not db.is_configured():
        raise db.GovernanceDBError("The governance database is not configured, so the reset cannot be recorded.")
    when = now or datetime.now(timezone.utc)
    try:
        result = await db.run(_reset_sync, agent_id, admin_id, ip, when)
    except db.GovernanceDBError:
        raise
    except Exception as exc:
        logger.error("kill switch: reset of %s failed and was rolled back (%s)", agent_id, type(exc).__name__)
        raise db.GovernanceDBError(f"Reset failed and was rolled back ({type(exc).__name__}). Nothing was changed.") from exc
    logger.warning("kill switch: agent %s reset by %s (%s entries cleared)", agent_id, admin_id, result["clearedEntries"])
    return result


# ---------------------------------------------------------------------------------------------- the kill-switch STATE
# reset_agent (above) clears an agent's conversation. The state below is different: while AgentState.killedAt is set the agent is OFF for the
# Orchestrator's LLM executor, which checks killed_agents() before it makes any API call. kill_agent / restore_agent flip it, each in one
# transaction together with an AdminAuditLog line (who, when), so the switch is itself accountable. Nothing here deletes AgentAuditLog.


def _iso(moment: Any) -> str | None:
    return None if moment is None else moment.isoformat(timespec="seconds") + "Z"


def _kill_sync(agent_id: str, killed_by: str, ip: str | None, now: datetime) -> dict[str, Any]:
    with db.transaction() as conn:
        cur = conn.cursor()
        cur.execute(
            'INSERT INTO "AgentState" ("agentId","conversationHistory","resetEpoch","constitutionalViolations","updatedAt") '
            "VALUES (%s,CAST('[]' AS jsonb),0,0,%s) ON CONFLICT (\"agentId\") DO NOTHING",
            (agent_id, db.naive_utc(now)),
        )
        # Only an agent that is NOT already killed changes: a second kill keeps the first who and when (accountability), and is reported.
        cur.execute(
            'UPDATE "AgentState" SET "killedAt" = %s, "killedBy" = %s, "updatedAt" = %s '
            'WHERE "agentId" = %s AND "killedAt" IS NULL RETURNING "killedAt","killedBy"',
            (db.naive_utc(now), killed_by, db.naive_utc(now), agent_id),
        )
        changed = db.fetch_all(cur)
        if not changed:
            cur.execute('SELECT "killedAt","killedBy" FROM "AgentState" WHERE "agentId" = %s', (agent_id,))
            row = db.fetch_all(cur)[0]
            return {"agentId": agent_id, "killedAt": _iso(row["killedAt"]), "killedBy": row["killedBy"], "alreadyKilled": True}
        cur.execute(
            'INSERT INTO "AdminAuditLog" ("actorId","action","targetType","targetId","details","ipAddress","timestamp") '
            "VALUES (%s,'agent_kill','Agent',%s,CAST(%s AS jsonb),%s,%s)",
            (killed_by, agent_id, db.json_param({"killedAt": now.isoformat()}), ip, db.naive_utc(now)),
        )
        return {"agentId": agent_id, "killedAt": _iso(changed[0]["killedAt"]), "killedBy": killed_by, "alreadyKilled": False}


def _restore_sync(agent_id: str, restored_by: str, ip: str | None, now: datetime) -> dict[str, Any]:
    with db.transaction() as conn:
        cur = conn.cursor()
        cur.execute(
            'UPDATE "AgentState" SET "killedAt" = NULL, "killedBy" = NULL, "updatedAt" = %s '
            'WHERE "agentId" = %s AND "killedAt" IS NOT NULL RETURNING "killedBy"',
            (db.naive_utc(now), agent_id),
        )
        changed = db.fetch_all(cur)
        if changed:
            cur.execute(
                'INSERT INTO "AdminAuditLog" ("actorId","action","targetType","targetId","details","ipAddress","timestamp") '
                "VALUES (%s,'agent_restore','Agent',%s,CAST(%s AS jsonb),%s,%s)",
                (restored_by, agent_id, db.json_param({"killedBy": changed[0]["killedBy"]}), ip, db.naive_utc(now)),
            )
        return {"agentId": agent_id, "restored": bool(changed)}


def _check_agent(agent_name: Any) -> str:
    if not isinstance(agent_name, str) or not registry.is_known(agent_name):
        raise UnknownAgentError(agent_name)
    if not db.is_configured():
        raise db.GovernanceDBError("The governance database is not configured, so the kill switch cannot be changed.")
    return agent_name


async def kill_agent(agent_name: str, killed_by: str, ip: str | None = None, now: datetime | None = None) -> dict[str, Any]:
    """
    Turn an agent OFF for the executor: sets AgentState.killedAt and killedBy. Idempotent (a second call keeps the first who and when and
    answers ``alreadyKilled: True``). Raises UnknownAgentError, ValueError (no ``killed_by``: it must be attributable) or db.GovernanceDBError;
    in every case nothing was changed.
    """
    agent_id = _check_agent(agent_name)
    if not isinstance(killed_by, str) or not killed_by.strip():
        raise ValueError("killed_by is required so the kill can be attributed")
    when = now or datetime.now(timezone.utc)
    try:
        result = await db.run(_kill_sync, agent_id, killed_by.strip(), ip, when)
    except Exception as exc:
        logger.error("kill switch: killing %s failed and was rolled back (%s)", agent_id, type(exc).__name__)
        raise db.GovernanceDBError(f"The kill failed and was rolled back ({type(exc).__name__}). Nothing was changed.") from exc
    if not result["alreadyKilled"]:
        logger.warning("kill switch: agent %s KILLED by %s", agent_id, killed_by)
    return result


async def restore_agent(agent_name: str, restored_by: str | None = None, ip: str | None = None, now: datetime | None = None) -> dict[str, Any]:
    """Turn an agent back ON: clears killedAt and killedBy. ``restored`` is False when it was not killed. Same errors as kill_agent."""
    agent_id = _check_agent(agent_name)
    when = now or datetime.now(timezone.utc)
    try:
        result = await db.run(_restore_sync, agent_id, (restored_by or "").strip() or "unknown", ip, when)
    except Exception as exc:
        logger.error("kill switch: restoring %s failed and was rolled back (%s)", agent_id, type(exc).__name__)
        raise db.GovernanceDBError(f"The restore failed and was rolled back ({type(exc).__name__}). Nothing was changed.") from exc
    if result["restored"]:
        logger.warning("kill switch: agent %s RESTORED by %s", agent_id, restored_by or "unknown")
    return result


class KillSwitchUnavailable(Exception):
    """The database is configured but the kill state could not be read. Callers must treat every agent as killed (fail closed)."""


def _undefined_column(exc: BaseException) -> bool:
    """Postgres 42703: the migration that adds killedAt has not been applied yet, so no agent can have been killed."""
    first = exc.args[0] if exc.args else None
    return isinstance(first, dict) and first.get("C") == "42703"


def _killed_sync(agent_ids: list[str]) -> dict[str, dict[str, Any]]:
    marks = ",".join(["%s"] * len(agent_ids))
    with db.transaction() as conn:
        cur = conn.cursor()
        cur.execute(
            f'SELECT "agentId","killedAt","killedBy" FROM "AgentState" WHERE "agentId" IN ({marks}) AND "killedAt" IS NOT NULL',
            tuple(agent_ids),
        )
        return {r["agentId"]: {"killed_at": _iso(r["killedAt"]), "killed_by": r["killedBy"]} for r in db.fetch_all(cur)}


async def killed_agents(agent_ids: list[str]) -> dict[str, dict[str, Any]]:
    """
    The agents among ``agent_ids`` whose kill switch is ON, as {agent_id: {killed_at, killed_by}}. Read-only.

    * database not configured: {} (nothing can have been killed, and the audit log is off too).
    * the killedAt column does not exist yet (migration not applied): {} (nobody can have been killed), logged.
    * any OTHER read problem: raises KillSwitchUnavailable. A safety control that cannot be read must not be assumed off.
    """
    if not agent_ids or not db.is_configured():
        return {}
    try:
        return await db.run(_killed_sync, list(agent_ids))
    except Exception as exc:
        if _undefined_column(exc):
            logger.warning("kill switch: AgentState.killedAt does not exist yet (apply the add_execution_meta_and_agent_kill_state migration)")
            return {}
        logger.error("kill switch: could not read the kill state (%s)", type(exc).__name__)
        raise KillSwitchUnavailable(type(exc).__name__) from exc

