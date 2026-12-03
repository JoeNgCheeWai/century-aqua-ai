-- AlterTable
-- The Orchestrator's LLM executor now writes one audit row per agent it runs, with the run's facts (tokens, cost, attempts, error, tier) in
-- executionMeta, and it refuses to run an agent whose kill switch is on. Both changes only ADD nullable columns; every existing row stays valid.
ALTER TABLE "AgentAuditLog" ADD COLUMN "executionMeta" JSONB;

-- AlterTable
ALTER TABLE "AgentState" ADD COLUMN "killedAt" TIMESTAMP(3),
ADD COLUMN "killedBy" TEXT;
