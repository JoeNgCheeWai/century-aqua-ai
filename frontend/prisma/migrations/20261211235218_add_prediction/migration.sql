-- CreateTable
-- Predictive memory (the orchestration layer's forecast tracking): one row per forecast an executive logged through record_prediction
-- (backend/app/agents/prediction_tools.py), now stored durably so it survives a Render redeploy. This migration only ADDS one table; it changes
-- nothing that exists. Source reliability factors and distilled rules stay in backend/var/orchestration_params.json, unaffected by this table.
CREATE TABLE "Prediction" (
    "id" TEXT NOT NULL,
    "agentRole" TEXT NOT NULL,
    "predictionType" TEXT NOT NULL,
    "metric" TEXT NOT NULL,
    "predictedValue" DOUBLE PRECISION NOT NULL,
    "unit" TEXT,
    "threshold" DOUBLE PRECISION,
    "targetDate" TIMESTAMP(3) NOT NULL,
    "status" TEXT NOT NULL DEFAULT 'open',
    "actualValue" DOUBLE PRECISION,
    "resolvedAt" TIMESTAMP(3),
    "confidence" DOUBLE PRECISION,
    "context" JSONB,
    "createdAt" TIMESTAMP(3) NOT NULL DEFAULT CURRENT_TIMESTAMP,
    "updatedAt" TIMESTAMP(3) NOT NULL,

    CONSTRAINT "Prediction_pkey" PRIMARY KEY ("id")
);

-- CreateIndex
CREATE INDEX "Prediction_agentRole_idx" ON "Prediction"("agentRole");

-- CreateIndex
CREATE INDEX "Prediction_status_idx" ON "Prediction"("status");

-- CreateIndex
CREATE INDEX "Prediction_targetDate_idx" ON "Prediction"("targetDate");
