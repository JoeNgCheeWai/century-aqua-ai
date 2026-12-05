-- AlterTable
-- FETCHER ORCHESTRATION (backend/app/orchestration): every page the fetcher ingests is tagged with the knowledge domain it was filling, the type of source it came
-- from and a 0..1 reliability score for that class of source. This migration only ADDS three nullable columns and an index to "IngestedSource"; no row is changed.
-- The backend works with or without it: until it is applied, ingestion falls back to the original insert (the tags still go into the vector metadata) and the
-- coverage tracker reports that coverage is unavailable instead of failing.
--
-- Every statement is IF NOT EXISTS, so it is safe to run on a database where it was already applied by hand (the SQL Editor in Neon, for example).
ALTER TABLE "IngestedSource"
  ADD COLUMN IF NOT EXISTS "domain" TEXT,
  ADD COLUMN IF NOT EXISTS "sourceType" TEXT,
  ADD COLUMN IF NOT EXISTS "reliability" DOUBLE PRECISION;

-- CreateIndex
CREATE INDEX IF NOT EXISTS "IngestedSource_domain_idx" ON "IngestedSource"("domain");
