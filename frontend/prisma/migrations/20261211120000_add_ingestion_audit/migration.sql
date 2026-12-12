-- CreateTable
-- The Sustainable Fetcher's audit trail (backend/scripts/sustainable_fetcher.py, backend/scripts/_fetch_common.py): one row per paper successfully
-- chunked, embedded and upserted to Pinecone. This migration only ADDS one table; it changes nothing that exists. Written by CODE only, after a
-- successful Pinecone upsert -- a paper that fails or is skipped as a duplicate gets no row.
CREATE TABLE "IngestionAudit" (
    "id" TEXT NOT NULL,
    "paperId" TEXT NOT NULL,
    "title" TEXT NOT NULL,
    "source" TEXT NOT NULL,
    "fetchDate" TIMESTAMP(3) NOT NULL DEFAULT CURRENT_TIMESTAMP,
    "agentAccess" TEXT[] NOT NULL DEFAULT ARRAY[]::TEXT[],
    "contentType" TEXT NOT NULL,
    "chunkCount" INTEGER NOT NULL DEFAULT 0,
    "tokenCostEstimate" INTEGER NOT NULL DEFAULT 0,
    "cooPrioritized" BOOLEAN NOT NULL DEFAULT false,
    "domain" TEXT NOT NULL,

    CONSTRAINT "IngestionAudit_pkey" PRIMARY KEY ("id")
);

-- CreateIndex
CREATE INDEX "IngestionAudit_paperId_idx" ON "IngestionAudit"("paperId");

-- CreateIndex
CREATE INDEX "IngestionAudit_domain_idx" ON "IngestionAudit"("domain");

-- CreateIndex
CREATE INDEX "IngestionAudit_fetchDate_idx" ON "IngestionAudit"("fetchDate");
