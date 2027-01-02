-- CreateTable
-- The Trajectory Exporter's Postgres store (backend/engine/governance/trajectory_exporter.py, PostgresSink). This migration only ADDS one table; it changes nothing that exists. The backend writes to it ONLY when
-- ENABLE_TRAJECTORY_EXPORT is on and TRAJECTORY_SINK=postgres (both default off), and works without it. ``record`` holds the whole redacted JSONL line; userHash is a keyed hash, never a user id.
CREATE TABLE "trajectories" (
    "id" TEXT NOT NULL,
    "domain" TEXT NOT NULL,
    "agentId" TEXT NOT NULL,
    "runType" TEXT NOT NULL,
    "userTier" TEXT NOT NULL,
    "userHash" TEXT NOT NULL,
    "qualityScore" DOUBLE PRECISION,
    "epistemicConfidence" DOUBLE PRECISION,
    "approvedByCoo" BOOLEAN,
    "tokenCount" INTEGER,
    "costUsd" DOUBLE PRECISION,
    "record" JSONB NOT NULL,
    "createdAt" TIMESTAMP(3) NOT NULL DEFAULT CURRENT_TIMESTAMP,

    CONSTRAINT "trajectories_pkey" PRIMARY KEY ("id")
);

-- CreateIndex
CREATE INDEX "trajectories_domain_createdAt_idx" ON "trajectories"("domain", "createdAt");

-- CreateIndex
CREATE INDEX "trajectories_runType_createdAt_idx" ON "trajectories"("runType", "createdAt");
