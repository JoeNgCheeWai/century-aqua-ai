-- AlterTable
-- EPISTEMIC MEMORY (backend/docs/epistemic_memory_design.md): where an executive memory came from and how far to trust it. This migration only ADDS six columns to
-- "ExecutiveMemory". It does not touch "status" (the lifecycle: active, probation, archived); the epistemic state lives in the new "reliability" column.
-- The backend works with or without it: until it is applied, a save falls back to the old insert, and a search shows no confidence and counts nothing.
--
-- Every column is IF NOT EXISTS, so it is safe to run on a database where it was already applied by hand (the SQL Editor in Neon, for example).
--
-- "sourceType" defaults to 'document' (the schema default). Every memory that existed BEFORE this migration was written by an executive's save_memory tool, which
-- is a user_interaction (a person's or an agent's statement in chat), not a library document. So, ONLY when this statement is the one that adds the column, those
-- existing rows are labelled user_interaction. A second run finds the column already there and changes nothing, so it can never relabel a later, correct row.
DO $$
BEGIN
  IF NOT EXISTS (
    SELECT 1 FROM information_schema.columns
    WHERE table_schema = current_schema() AND table_name = 'ExecutiveMemory' AND column_name = 'sourceType'
  ) THEN
    ALTER TABLE "ExecutiveMemory" ADD COLUMN "sourceType" TEXT NOT NULL DEFAULT 'document';
    UPDATE "ExecutiveMemory" SET "sourceType" = 'user_interaction';
  END IF;
END $$;

ALTER TABLE "ExecutiveMemory"
  ADD COLUMN IF NOT EXISTS "sourceId" TEXT,
  ADD COLUMN IF NOT EXISTS "reliability" TEXT NOT NULL DEFAULT 'unverified',
  ADD COLUMN IF NOT EXISTS "lastVerifiedAt" TIMESTAMP(3),
  ADD COLUMN IF NOT EXISTS "recallCount" INTEGER NOT NULL DEFAULT 0,
  ADD COLUMN IF NOT EXISTS "citationCount" INTEGER NOT NULL DEFAULT 0;
