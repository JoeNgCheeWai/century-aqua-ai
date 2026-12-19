-- CreateTable
-- The GAUSSIAN OPTIMIZER's learned state (backend/app/governance/gaussian_state_store.py), moved off Render's ephemeral disk (backend/var/gaussian_optimizer.json and the "rag_config" /
-- "memory_config" sections of backend/var/orchestration_params.json), which was lost on every redeploy. This migration only ADDS two tables; it changes nothing that exists. The backend
-- reads and writes them ONLY when ENABLE_GAUSSIAN_RAG_OPTIMIZATION is on (default off), and works with or without them: until this is applied the store falls back to the JSON files.
-- No query text, answer text or document excerpt is stored: observations hold numbers, the config columns hold the entry the daily job adopted.

-- One row per (tier, query type): the newest observations and the tuned RAG and memory configuration.
CREATE TABLE "GaussianState" (
    "id" TEXT NOT NULL,
    "tier" TEXT NOT NULL,
    "queryType" TEXT NOT NULL,
    "observations" JSONB NOT NULL DEFAULT '[]',
    "ragConfig" JSONB,
    "memoryConfig" JSONB,
    "createdAt" TIMESTAMP(3) NOT NULL DEFAULT CURRENT_TIMESTAMP,
    "updatedAt" TIMESTAMP(3) NOT NULL,

    CONSTRAINT "GaussianState_pkey" PRIMARY KEY ("id")
);

-- The harvest watermark: the newest AgentAuditLog row time already turned into observations (one row, key "audit_log").
CREATE TABLE "GaussianHarvestState" (
    "key" TEXT NOT NULL,
    "harvestedUntil" TEXT,
    "updatedAt" TIMESTAMP(3) NOT NULL,

    CONSTRAINT "GaussianHarvestState_pkey" PRIMARY KEY ("key")
);

-- CreateIndex
CREATE UNIQUE INDEX "GaussianState_tier_queryType_key" ON "GaussianState"("tier", "queryType");
