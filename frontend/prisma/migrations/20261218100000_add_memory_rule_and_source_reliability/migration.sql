-- CreateTable
-- The orchestration memory controller's LEARNED STATE, moved off Render's ephemeral disk (backend/var/orchestration_params.json, sections "rules" and "sources"), which was
-- lost on every redeploy. This migration only ADDS two tables; it changes nothing that exists. The backend works with or without it: until it is applied the store reads and
-- writes the JSON file exactly as before (backend/app/orchestration/optimization_engine.py, PgParamStore).

-- Distilled rules: one row per cluster of similar raw episodes (MemoryRule.id is the deterministic cluster id, so a retried consolidation refreshes the row).
CREATE TABLE "MemoryRule" (
    "id" TEXT NOT NULL,
    "owner" TEXT NOT NULL,
    "role" TEXT NOT NULL,
    "rule" TEXT NOT NULL,
    "episodes" INTEGER NOT NULL,
    "sourceVectorIds" TEXT[] DEFAULT ARRAY[]::TEXT[],
    "status" TEXT NOT NULL DEFAULT 'active',
    "createdAt" TIMESTAMP(3) NOT NULL DEFAULT CURRENT_TIMESTAMP,
    "updatedAt" TIMESTAMP(3) NOT NULL,

    CONSTRAINT "MemoryRule_pkey" PRIMARY KEY ("id")
);

-- Source reliability: the reception factor (how people received answers that cited the source) and the prediction factor (whether its measured predictions held), and their product.
CREATE TABLE "SourceReliability" (
    "source" TEXT NOT NULL,
    "receptionFactor" DOUBLE PRECISION NOT NULL DEFAULT 1.0,
    "predictionFactor" DOUBLE PRECISION NOT NULL DEFAULT 1.0,
    "factor" DOUBLE PRECISION NOT NULL DEFAULT 1.0,
    "claims" INTEGER NOT NULL DEFAULT 0,
    "confirmed" INTEGER NOT NULL DEFAULT 0,
    "rejected" INTEGER NOT NULL DEFAULT 0,
    "resolved" INTEGER NOT NULL DEFAULT 0,
    "missed" INTEGER NOT NULL DEFAULT 0,
    "appliedPredictions" TEXT[] DEFAULT ARRAY[]::TEXT[],
    "createdAt" TIMESTAMP(3) NOT NULL DEFAULT CURRENT_TIMESTAMP,
    "updatedAt" TIMESTAMP(3) NOT NULL,

    CONSTRAINT "SourceReliability_pkey" PRIMARY KEY ("source")
);

-- CreateIndex
CREATE INDEX "MemoryRule_owner_status_idx" ON "MemoryRule"("owner", "status");
